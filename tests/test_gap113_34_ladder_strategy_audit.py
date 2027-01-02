#!/usr/bin/env python3
"""Unit tests for ladder_strategy.py - DRY-only, pure/mocked fixtures.

Deep edge audit (GAP113-34). The three prior ladder suites
(tests/test_gap63_04_gap63_ladder_strategy.py, test_gap102_17_gap102_ladder_strategy.py,
test_gap100_23_gap100_ladder_strategy.py) cover the core math and basic plan_orders
paths. This file pins ONLY the edges they leave open:

  * plan_orders boundary inclusivity at exactly PRICE_FLOOR_C / PRICE_CEIL_C
    (1.0 / 99.0 cents are accepted; 0.99 / 99.01 are rejected) - the prior suites
    test 0.0/1.0 rejection and only assert the constants, not the inclusive bounds;
  * exact hold-window bounds (minutes 1.0 / 240.0 accepted, just outside rejected);
  * toxicity-surcharge band edges (5.0 / 45.0 / 55.0 / 95.0 inclusive) and the
    exact 7.0-minute cut (>= 7 applies, 6.999 does not);
  * NO-side tail discount edges at exactly 20.0 / 80.0 (<= / >=) and not just outside;
  * ml override without spot/sigma falls back to the lognormal fair (predict not called);
  * basis noise silently dropped when spot/sigma are omitted (quirk, pinned as-is);
  * summarise median includes boundary-rejected rungs with required_c 0.0 (quirk);
  * layered(layers=0) -> [] and layered(layers=-1) returns all-but-last (GAP, reported);
  * main() CLI: --basis/--basis-noise parsing (trim/uppercase/skip malformed, invalid
    float raises ValueError - GAP), basis-adjusted spot used for planning, noise and
    safety pass-through, ml model loaded and passed, asset with no spot/vol skipped,
    and the zero-sigma_now print division crash (GAP).

All git/network/keys/services avoided: pure fixtures and monkeypatched module seams.
ASCII only. No production edits.
"""

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import ladder_strategy as mod


def _row(price_c, fair_c, minutes=30.0, strike=50000.0):
    """Build a crossvenue.three_way-shaped row from cents."""
    return {
        "strike": strike,
        "kalshi": price_c / 100.0,
        "fair": fair_c / 100.0,
        "minutes_left": minutes,
    }


def _plan(strike=50000.0, side="YES", price=50.0, fair=52.0, gross=2.0,
          required=1.75, net=0.25, tradeable=True, reason="ok"):
    return mod.Plan(strike, side, price, fair, gross, required, net, tradeable, reason)


class TestPlanOrdersBoundaryInclusivity:
    """Exact floor/ceil are accepted (inclusive), just outside is rejected."""

    def test_price_floor_exactly_1c_accepted(self):
        plans = mod.plan_orders([_row(1.0, 3.0)])
        assert len(plans) == 1
        assert plans[0].price_c == 1.0
        assert plans[0].tradeable is True
        assert plans[0].reason == "ok"

    def test_price_ceil_exactly_99c_accepted(self):
        plans = mod.plan_orders([_row(99.0, 97.0)])
        assert len(plans) == 1
        assert plans[0].price_c == 99.0
        assert plans[0].tradeable is True
        assert plans[0].reason == "ok"

    def test_just_below_floor_rejected(self):
        plans = mod.plan_orders([_row(0.99, 3.0)])
        assert plans[0].tradeable is False
        assert plans[0].reason == "price at boundary"

    def test_just_above_ceil_rejected(self):
        plans = mod.plan_orders([_row(99.01, 97.0)])
        assert plans[0].tradeable is False
        assert plans[0].reason == "price at boundary"


class TestPlanOrdersHoldWindowBounds:
    """Exact min/max minutes are accepted; just outside is rejected."""

    def test_minutes_exactly_min_accepted(self):
        plans = mod.plan_orders([_row(50.0, 52.0, minutes=1.0)])
        assert plans[0].tradeable is True
        assert plans[0].reason == "ok"

    def test_minutes_exactly_max_accepted(self):
        plans = mod.plan_orders([_row(50.0, 52.0, minutes=240.0)])
        assert plans[0].tradeable is True
        assert plans[0].reason == "ok"

    def test_minutes_just_below_min_rejected(self):
        plans = mod.plan_orders([_row(50.0, 52.0, minutes=0.999)])
        assert plans[0].tradeable is False
        assert "min outside hold window" in plans[0].reason

    def test_minutes_just_above_max_rejected(self):
        plans = mod.plan_orders([_row(50.0, 52.0, minutes=240.001)])
        assert plans[0].tradeable is False
        assert "min outside hold window" in plans[0].reason


class TestToxicityBandEdges:
    """Surcharge applies exactly on 5-45 / 55-95 inclusive at minutes >= 7."""

    @pytest.mark.parametrize("price,in_band", [
        (5.0, True), (4.999, False),
        (45.0, True), (45.001, False),
        (55.0, True), (54.999, False),
        (95.0, True), (95.001, False),
    ])
    def test_band_edges(self, price, in_band):
        plans = mod.plan_orders([_row(price, price + 2.0, minutes=30.0)])
        base = mod.taker_fee_cents(price)
        expected = base + (mod.TOXICITY_SURCHARGE_C if in_band else 0.0)
        assert plans[0].required_c == pytest.approx(expected, abs=1e-9)

    def test_minutes_exactly_7_applies_surcharge(self):
        at7 = mod.plan_orders([_row(30.0, 32.0, minutes=7.0)])[0]
        below = mod.plan_orders([_row(30.0, 32.0, minutes=6.999)])[0]
        base = mod.taker_fee_cents(30.0)
        assert at7.required_c == pytest.approx(base + mod.TOXICITY_SURCHARGE_C, abs=1e-9)
        assert below.required_c == pytest.approx(base, abs=1e-9)


class TestNoSideTailDiscountEdges:
    """NO discount at exactly 20.0 / 80.0 (<= / >=), minutes < 7 to isolate."""

    @pytest.mark.parametrize("price,tail", [
        (20.0, True), (20.01, False),
        (80.0, True), (79.99, False),
    ])
    def test_tail_edges(self, price, tail):
        plans = mod.plan_orders([_row(price, price - 1.0, minutes=6.0)])
        assert plans[0].side == "NO"
        base = mod.taker_fee_cents(price)
        expected = base - (mod.NO_SIDE_EDGE_DISCOUNT_C if tail else 0.0)
        assert plans[0].required_c == pytest.approx(expected, abs=1e-9)


class TestPlanOrdersQuirks:
    """Documented quirks pinned as-is (not weakened)."""

    def test_ml_override_without_spot_falls_back_to_lognormal(self):
        class _ML:
            def __init__(self):
                self.called = False

            def predict_proba(self, row, spot, sigma, minutes):
                self.called = True
                return 0.99

        ml = _ML()
        plans = mod.plan_orders([_row(50.0, 60.0)], ml=ml, spot=None, sigma_min=None)
        assert ml.called is False  # spot/sigma missing -> lognormal path
        assert plans[0].fair_c == pytest.approx(60.0)
        assert plans[0].tradeable is True

    def test_basis_noise_dropped_without_spot_or_sigma(self):
        # Quirk: basis_stdev_dollars is ignored unless spot AND sigma_min are given.
        plans = mod.plan_orders(
            [_row(50.0, 52.0)], basis_stdev_dollars=10.0, spot=None, sigma_min=None,
        )
        assert plans[0].noise_c == 0.0
        assert plans[0].required_c == pytest.approx(mod.taker_fee_cents(50.0), abs=1e-9)


class TestLayeredSummariseEdges:
    def test_layered_zero_layers_returns_empty(self):
        plans = [_plan(), _plan(price=48.0, fair=52.0, gross=4.0, net=2.0)]
        assert mod.layered(plans, layers=0) == []

    def test_layered_negative_layers_known_gap(self):
        # GAP (reported, not fixed): layered(plans, -1) slices off the LAST rung
        # instead of returning empty - the CLI --layers -1 path reaches it.
        # Plans are sorted by -net_edge, so the LOWEST-net rung is what vanishes.
        plans = [_plan(net=3.0), _plan(price=48.0, net=2.0), _plan(price=46.0, net=1.0)]
        out = mod.layered(plans, layers=-1)
        assert len(out) == len(plans) - 1
        assert not any(p.net_edge_c == 1.0 for p in out)  # lowest net dropped

    def test_summarise_median_includes_zero_required_rejects(self):
        # Quirk: summarise medians required_c over ALL rungs, and boundary-rejected
        # rungs carry required_c 0.0, so the median is diluted by rejects.
        plans = mod.plan_orders([
            _row(50.0, 52.0),
            _row(0.0, 52.0),  # boundary reject, required_c stays 0.0
        ])
        s = mod.summarise(plans)
        assert s["rungs"] == 2
        assert s["tradeable"] == 1
        assert s["median_required_c"] == pytest.approx(0.875, abs=1e-9)


class TestMainCliEdges:
    """main() is the largest function but prior suites cover 2 smoke tests only."""

    @pytest.fixture
    def env(self, monkeypatch):
        """Mock every network/feed seam; return the row fixture and three_way log."""
        rows = [_row(50.0, 52.0, minutes=30.0)]
        three_way_spots = []

        class _Ok:
            ok = True

        monkeypatch.setattr(mod.cv, "discover_kalshi_events", lambda: ["evt1"])
        monkeypatch.setattr(mod.cv, "parse_kalshi_event", lambda e: ("BTC", "TICK"))
        # candidate_pm_slugs expects a real datetime and would hit the venue
        # harvest; the Polymarket side is out of scope for ladder planning.
        monkeypatch.setattr(mod.cv, "candidate_pm_slugs", lambda asset, expiry: ["poly1"])
        monkeypatch.setattr(mod.cv, "fetch_kalshi_ladder", lambda e: _Ok())
        monkeypatch.setattr(mod.cv, "fetch_pm_ladder", lambda slug: _Ok())
        monkeypatch.setattr(mod.binance_feed, "composite_price", lambda s: 50000.0)
        monkeypatch.setattr(mod.binance_feed, "composite_sigma",
                            lambda s, lookback: 0.01)
        monkeypatch.setattr(mod, "implied_spot",
                            lambda rows_, sigma, minutes: 50001.0)

        def three_way(kalshi, poly, spot, sigma):
            three_way_spots.append(spot)
            return rows

        monkeypatch.setattr(mod.cv, "three_way", three_way)
        return rows, three_way_spots

    def test_main_no_basis_prints_no_trade_and_returns_zero(self, env, capsys, monkeypatch):
        rows, spots = env
        monkeypatch.setattr(sys, "argv", ["ladder_strategy.py"])
        assert mod.main() == 0
        out = capsys.readouterr().out
        assert "NO TRADE: basis unestimated for BTC" in out
        assert "nothing clears the adverse-selection bar" in out
        # planning is skipped without a basis; only the probe three_way ran
        assert spots == [50000.0]

    def test_main_uses_basis_adjusted_spot_and_passes_options(self, env, capsys, monkeypatch):
        rows, spots = env
        captured = {}

        def fake_plan(rows_, **kwargs):
            captured["rows"] = rows_
            captured["kwargs"] = kwargs
            return [_plan()]

        monkeypatch.setattr(mod, "plan_orders", fake_plan)
        layered_layers = []
        monkeypatch.setattr(mod, "layered",
                            lambda plans, layers=3: layered_layers.append(layers) or plans[:layers])
        monkeypatch.setattr(sys, "argv", [
            "ladder_strategy.py",
            "--basis", "BTC=13.46",
            "--basis-noise", "BTC=21.02",
            "--layers", "2",
            "--safety", "1.5",
        ])
        assert mod.main() == 0
        # planning uses spot + basis (Kalshi's reference), not the composite spot
        assert spots == [pytest.approx(50000.0), pytest.approx(50013.46)]
        assert captured["rows"] is rows
        assert captured["kwargs"]["spot"] == pytest.approx(50013.46)
        assert captured["kwargs"]["sigma_min"] == pytest.approx(0.01)
        assert captured["kwargs"]["basis_stdev_dollars"] == pytest.approx(21.02)
        assert captured["kwargs"]["safety"] == pytest.approx(1.5)
        assert captured["kwargs"]["vol_mult"] == pytest.approx(1.0)
        assert captured["kwargs"]["ml"] is None
        assert layered_layers == [2]
        assert "LAYER YES 50,000" in capsys.readouterr().out

    def test_main_basis_parsing_trims_uppercases_and_skips_malformed(self, env, capsys, monkeypatch):
        rows, spots = env
        captured = {}

        def fake_plan(rows_, **kwargs):
            captured["kwargs"] = kwargs
            return [_plan()]

        monkeypatch.setattr(mod, "plan_orders", fake_plan)
        monkeypatch.setattr(sys, "argv", [
            "ladder_strategy.py",
            "--basis", " btc = 13.46 ",   # trimmed + uppercased key
            "--basis", "NODOT",            # no '=' -> skipped, not a crash
        ])
        assert mod.main() == 0
        assert spots[1] == pytest.approx(50013.46)
        assert captured["kwargs"]["spot"] == pytest.approx(50013.46)

    def test_main_invalid_basis_float_raises_value_error_gap(self, env, monkeypatch):
        # GAP (reported, not fixed): argparse does not validate --basis/--basis-noise
        # floats, so an invalid value raises ValueError with a traceback instead of
        # a clean usage error. Pinned as observed; production not edited.
        monkeypatch.setattr(sys, "argv", ["ladder_strategy.py", "--basis", "BTC=notafloat"])
        with pytest.raises(ValueError):
            mod.main()

    def test_main_ml_model_loaded_and_passed(self, env, capsys, monkeypatch):
        sentinel = object()

        class _MLFairValue:
            @staticmethod
            def load(path):
                assert path == "/tmp/fake_model.pt"
                return sentinel

        fake = types.ModuleType("ml_model")
        fake.MLFairValue = _MLFairValue
        monkeypatch.setitem(sys.modules, "ml_model", fake)
        captured = {}

        def fake_plan(rows_, **kwargs):
            captured["kwargs"] = kwargs
            return [_plan()]

        monkeypatch.setattr(mod, "plan_orders", fake_plan)
        monkeypatch.setattr(sys, "argv", [
            "ladder_strategy.py", "--basis", "BTC=13.46",
            "--ml-model", "/tmp/fake_model.pt",
        ])
        assert mod.main() == 0
        assert captured["kwargs"]["ml"] is sentinel
        assert "ML model loaded from /tmp/fake_model.pt" in capsys.readouterr().out

    def test_main_skips_asset_without_spot_vol_and_continues(self, env, capsys, monkeypatch):
        rows, spots = env
        prices = {"BTCUSDT": None, "ETHUSDT": 3000.0}
        monkeypatch.setattr(mod.binance_feed, "composite_price",
                            lambda s: prices.get(s))
        monkeypatch.setattr(mod.cv, "parse_kalshi_event", lambda e: ("ETH", "TICK2"))
        monkeypatch.setattr(mod, "implied_spot",
                            lambda rows_, sigma, minutes: 3001.0)
        captured = {}

        def fake_plan(rows_, **kwargs):
            captured["kwargs"] = kwargs
            return [_plan(strike=30000.0, price=50.0, fair=52.0)]

        monkeypatch.setattr(mod, "plan_orders", fake_plan)
        monkeypatch.setattr(sys, "argv", ["ladder_strategy.py", "--basis", "ETH=5.0"])
        assert mod.main() == 0
        out = capsys.readouterr().out
        assert "BTCUSDT: no spot/vol" in out
        assert captured["kwargs"]["spot"] == pytest.approx(3005.0)
        # BTC was skipped before any planning; ETH planned once
        assert len(spots) == 2  # BTC probe + ETH probe (implied_spot pass)

    def test_main_zero_sigma_now_divides_by_zero_gap(self, env, monkeypatch):
        # GAP (reported, not fixed): the basis-percent print divides by sigma_now
        # without a zero guard, so a flat-feed sigma of 0.0 crashes after fetching.
        monkeypatch.setattr(mod.binance_feed, "composite_sigma",
                            lambda s, lookback: 0.0 if lookback == 60 else 0.01)
        monkeypatch.setattr(mod, "implied_spot",
                            lambda rows_, sigma, minutes: 50001.0)
        monkeypatch.setattr(sys, "argv", ["ladder_strategy.py", "--basis", "BTC=13.46"])
        with pytest.raises(ZeroDivisionError):
            mod.main()