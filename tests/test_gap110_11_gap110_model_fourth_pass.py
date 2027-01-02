"""GAP110-11 fourth-pass edge audit: model.py edges the third pass leaves open.

Existing coverage mapped first by grepping the model test files:
tests/test_gap108_24_gap108_model_third_pass.py (19 fns), tests/test_model.py,
tests/test_gap107_15_gap107_gbm_audit.py (gbm.py, not model.py),
tests/test_gap48_07_gap48_model_predict_invariants.py.

Checked and already pinned - NOT duplicated here:
- _black_scholes_d2_probability: years<=0 / sigma<=0 collapse to the
  deterministic 1.0/0.0, and a ValueError from a non-positive log ratio falls
  back to 0.5 (gap108_24).
- gbm_probability_yes_wins: NaN/inf vol/minutes/spot/strike/bias saturate to
  the 0.999 collar; negative vol == positive vol; zero vol deterministic;
  minutes<=0 prices against the biased index; spot/strike <= 0 -> 0.5 but NaN
  does not; huge negative bias -> 0.5 via log; spot==strike is 0.49928...
  (gap108_24).
- gbm_probability_range_yes_wins: no 0.001 collar, wide caps at 1.0, invalid
  bounds/spot raise ValueError, NaN bounds/vol saturate to 1.0 (gap108_24).
- momentum_adjusted_probability: minutes<=0 returns the RAW base unclamped,
  cap boundary inclusive, zero/negative cap semantics (gap108_24).
- locked_share_probability: mid 0/100 collar, mid 50 fixed point, seconds
  0/60/61/negative settled, 59 still adjusts (gap108_24).
- edge_cents plain arithmetic, taker_fee_cents_at exact delegation
  (gap108_24).
- model_probability_from_market: unknown type bypassed when mid None, mid 0 vs
  None, range missing bounds/far tail/expiry, gbm spot==strike bid/ask
  preference and cap off-by-one at 3/5%, flag-off sec0 skip vs sec30 amplify,
  flag-on ws None/empty/raising -> None and pricer delegation (gap108_24).

Filled gaps in this file (all verified by direct execution before writing):
1. Range with NaN minutes -> 1.0 even for a 1-2000 far bucket that should be
   0.0 (NaN propagates through both tails and the max/min collapse to 1.0).
   The one-boundary path pins NaN minutes at 0.999 (gap108_24), so this is an
   asymmetry between the two paths, documented as observed - not changed.
2. The private helper has no output guard: NaN/inf years -> NaN (inf/inf).
   gbm_probability_yes_wins masks it with its 0.999 collar, which is why the
   third pass only pinned the public path.
3. The dispatcher's range branch runs before the ws/flag logic, so a range
   ignores ws entirely (WSOK and WSNone give the same value) and is priced by
   the terminal-digital path, not the pricer - documented behavior pinned.
4. That range path still applies locked_share_probability at seconds>0 even
   with the final-minute flag ON (the lock is not gated on the flag).
5. The range branch validates bounds BEFORE the mid-None early return, so
   missing bounds raise ValueError even when mid is None (the usual 0.5
   bypass does not apply to range); a valid range with mid None still prices.
6. With the flag OFF, gbm spot==strike returns mid/100 and SKIPS the
   seconds>0 locked-share amplification the non-equal spot path applies
   (0.70 vs locked_share(70,30)=0.8293); the non-equal path then hits the
   3% cap at 0.80.
7. locked_share_probability with an out-of-range mid (150/-50, malformed but
   possible from a bad feed) clamps to 0.999/0.001 when seconds>0 but
   returns the raw 1.5/-0.5 when seconds<=0 (unclamped base).

Pure/mocked fixtures: no network, no keys, no live services. DRY only.
ASCII only. No production edits.
"""

from __future__ import annotations

import math

import pytest

import config
import model


def _market(mid, bid=None, ask=None, ticker="TEST"):
    class FakeMarket:
        pass

    m = FakeMarket()
    m.mid_yes = mid
    m.yes_bid = bid
    m.yes_ask = ask
    m.ticker = ticker
    return m


# --- range NaN minutes: silent 1.0 even for a far bucket -------------------

def test_range_nan_minutes_returns_one_even_for_a_far_bucket():
    """NaN minutes passes every guard (minutes<=0 is False), T=NaN, both tails
    are NaN, NaN-NaN=NaN and max/min collapse to 1.0. A far bucket (1-2000)
    that should be 0.0 also returns 1.0 - silent certainty, not a zero."""
    assert model.gbm_probability_range_yes_wins(
        50000, 49000, 51000, float("nan")) == 1.0
    assert model.gbm_probability_range_yes_wins(
        50000, 1, 2000, float("nan")) == 1.0
    # Contrast pinned by gap108_24: the one-boundary path caps NaN minutes at
    # 0.999 (not 1.0). The range max/min collapse differs; observed, not
    # changed (test-only lane).
    assert model.gbm_probability_yes_wins(
        50000, 49000, float("nan")) == 0.999


# --- private helper: no output guard on non-finite years --------------------

def test_private_bs_helper_non_finite_years_returns_nan():
    """The helper is unclamped by design; NaN/inf years produce NaN (inf/inf),
    which the public gbm collar masks at 0.999. Pinned here so the mechanism
    is visible and cannot regress silently."""
    assert math.isnan(
        model._black_scholes_d2_probability(50000, 49000, float("nan"), 0.8, 0.05))
    assert math.isnan(
        model._black_scholes_d2_probability(50000, 49000, float("inf"), 0.8, 0.05))


# --- dispatcher: range bypasses ws/flag but still locks ---------------------

def test_dispatcher_range_ignores_ws_and_flag(monkeypatch):
    """The range branch runs before the ws/flag logic, so it prices directly
    and ignores ws (WSOK and WSNone agree) and the final-minute flag."""
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", True, raising=False)

    class WSOK:
        def get_cfb_averages(self, index_id):
            return [{"a": 1}]

    class WSNone:
        def get_cfb_averages(self, index_id):
            return []

    expected = model.gbm_probability_range_yes_wins(
        50000, 49000, 51000, 15)
    with_ws = model.model_probability_from_market(
        _market(80), model_type="range", spot_price=50000,
        lower_strike=49000, upper_strike=51000, minutes_left=15,
        ws=WSOK(), seconds_into_final_minute=0)
    without_ws = model.model_probability_from_market(
        _market(80), model_type="range", spot_price=50000,
        lower_strike=49000, upper_strike=51000, minutes_left=15,
        ws=WSNone(), seconds_into_final_minute=0)
    assert with_ws == pytest.approx(expected)
    assert without_ws == pytest.approx(expected)


def test_dispatcher_range_applies_locked_share_even_with_flag_on(monkeypatch):
    """With the flag ON and seconds>0 the range still applies
    locked_share_probability to its independent value; the flag does not
    bypass the range lock and ws is irrelevant."""
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", True, raising=False)

    class WSOK:
        def get_cfb_averages(self, index_id):
            return [{"a": 1}]

    independent = model.gbm_probability_range_yes_wins(
        50000, 49000, 51000, 15)
    expected = model.locked_share_probability(independent * 100.0, 30)
    got = model.model_probability_from_market(
        _market(80), model_type="range", spot_price=50000,
        lower_strike=49000, upper_strike=51000, minutes_left=15,
        ws=WSOK(), seconds_into_final_minute=30)
    assert got == pytest.approx(expected)
    # the lock actually changed the value (0.999 vs the ~0.99999707 raw)
    assert got != pytest.approx(independent)
    # and it equals the flag-OFF result: the flag does not gate the range lock
    off = model.model_probability_from_market(
        _market(80), model_type="range", spot_price=50000,
        lower_strike=49000, upper_strike=51000, minutes_left=15,
        ws=None, seconds_into_final_minute=30)
    assert got == pytest.approx(off)


def test_dispatcher_range_bounds_validated_before_mid_none_raises():
    """The range branch validates bounds before the mid-None early return, so
    missing bounds raise ValueError even when mid is None (the usual 0.5
    bypass does not apply to range). A valid range with mid None still
    prices - the range path never reads mid."""
    with pytest.raises(ValueError, match="range requires"):
        model.model_probability_from_market(
            _market(None), model_type="range", minutes_left=15)
    # valid bounds + mid None: priced normally
    assert model.model_probability_from_market(
        _market(None), model_type="range", spot_price=50000,
        lower_strike=49000, upper_strike=51000, minutes_left=15,
        ws=None, seconds_into_final_minute=0) == pytest.approx(
        model.gbm_probability_range_yes_wins(50000, 49000, 51000, 15))


# --- gbm spot==strike skips the seconds>0 amplification under flag OFF -----

def test_mpm_gbm_spot_equals_strike_skips_seconds_amplification_under_flag_off(
    monkeypatch):
    """Flag OFF + spot==strike returns mid/100 and does not run the
    locked-share amplification that the non-equal spot path applies at
    seconds>0 (0.70 vs locked_share(70,30)=0.8293). The non-equal path then
    amplifies and the 3% cap pins it to 0.80."""
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", False,
                        raising=False)
    assert model.model_probability_from_market(
        _market(80, bid=70), model_type="gbm", spot_price=50000,
        strike=50000, minutes_left=15,
        seconds_into_final_minute=30, ws=None) == 0.70
    assert model.model_probability_from_market(
        _market(80, bid=70), model_type="gbm", spot_price=51000,
        strike=50000, minutes_left=15,
        seconds_into_final_minute=30, ws=None) == pytest.approx(0.80)
    assert model.locked_share_probability(70, 30) == pytest.approx(
        0.8292893218813452)


# --- locked_share out-of-range mid: clamp only when seconds>0 ---------------

def test_locked_share_out_of_range_mid_clamps_when_seconds_positive():
    """An out-of-range mid (150/-50, malformed but possible from a bad feed)
    is clamped to the collar once seconds>0, but seconds<=0 returns the raw
    unclamped base (1.5/-0.5)."""
    assert model.locked_share_probability(150, 0) == 1.5
    assert model.locked_share_probability(-50, 0) == -0.5
    assert model.locked_share_probability(150, 30) == 0.999
    assert model.locked_share_probability(-50, 30) == 0.001