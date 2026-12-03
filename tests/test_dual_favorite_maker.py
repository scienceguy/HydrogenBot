from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from tools.microstructure_features import (
    L2Snapshot,
    RollingMicrostructureTracker,
    compute_fast_hurst,
)
from tools.parquet_event_loader import (
    load_trade_events_from_parquet,
    normalize_l2_dataframe,
    write_sample_l2_parquet,
)
from tools.sweep_harness import (
    SweepConfig,
    TradeEvent,
    run_single_backtest,
    size_micro_bankroll_contracts,
)


def test_micro_bankroll_kalshi_integer_lot_floor() -> None:
    # $9.81 equity at 80c should permit 1 integer contract via micro-bankroll floor
    contracts = size_micro_bankroll_contracts(
        equity=9.81,
        price_cents=80,
        p_win=0.86,
        fee_per_contract=0.01,
        kelly_fraction=0.15,
        dd_scale=1.0,
    )
    assert contracts == 1

    # Below 8x contract cost ($6.48), integer floor disables to protect balance
    zero_contracts = size_micro_bankroll_contracts(
        equity=5.00,
        price_cents=80,
        p_win=0.86,
        fee_per_contract=0.01,
        kelly_fraction=0.15,
        dd_scale=1.0,
    )
    assert zero_contracts == 0


def test_symmetric_yes_and_no_favorite_entries() -> None:
    cfg = SweepConfig(
        venue="polymarket_us",
        initial_equity=35.00,
        entry_min_cents=70,
        entry_max_cents=85,
        kelly_fraction=0.25,
        min_strike_z=1.0,
        vwm_drift_max=0.025,
        hurst_max=0.50,
        expiry_cutoff_mult=1.0,
        max_concurrent=4,
        min_net_edge_cents=1.5,
    )
    events = [
        TradeEvent(1000, "MKT-YES", "BTC", "15m", "YES", 78, 0.85, 96000.0, 95000.0, 0.0003, 600.0, 0.005, 0.42, 1),
        TradeEvent(1020, "MKT-NO", "ETH", "15m", "NO", 76, 0.84, 3300.0, 3400.0, 0.0003, 600.0, 0.004, 0.41, 1),
    ]
    res = run_single_backtest(events, cfg)
    assert res["trades"] == 2
    assert res["win_rate_pct"] == 100.0
    assert res["final_equity"] > 35.00


def test_tiered_equity_shield_hard_stop_at_10_pct() -> None:
    cfg = SweepConfig(
        venue="polymarket_us",
        initial_equity=35.00,
        entry_min_cents=70,
        entry_max_cents=85,
        kelly_fraction=0.30,
        min_strike_z=0.5,
        vwm_drift_max=0.05,
        hurst_max=0.60,
        expiry_cutoff_mult=1.0,
    )
    # Consecutive full losses trigger Tier 3 (-10%) hard stop before all 10 events execute
    losing_events = [
        TradeEvent(1000 + i * 30, f"LOSS-{i}", "SOL", "1h", "YES", 80, 0.88, 215.0, 210.0, 0.0002, 2400.0, 0.0, 0.40, 0)
        for i in range(10)
    ]
    res = run_single_backtest(losing_events, cfg)
    assert res["trades"] < 10
    assert res["final_equity"] >= 28.00


def test_hurst_and_microstructure_p95_latency() -> None:
    flat_series = np.array([100.0 + (0.02 if i % 2 == 0 else -0.02) for i in range(32)])
    trend_series = np.linspace(100.0, 105.0, 32)
    assert compute_fast_hurst(flat_series) < 0.45
    assert compute_fast_hurst(trend_series) > 0.55

    tracker = RollingMicrostructureTracker(timeframe="15m")
    latencies_ms: list[float] = []
    # conftest.py starts tracemalloc globally (thread-leak diagnosis); it
    # instruments every allocation and inflates the tracker's ~50 allocs/call
    # from ~0.09ms true p95 to ~2.2ms. Pause it for the measurement and
    # restore tracing after so other tests keep their contract.
    import gc as _gc
    import tracemalloc as _tm
    _was_tracing = _tm.is_tracing()
    if _was_tracing:
        _tm.stop()
    _gc.disable()
    try:
        for i in range(1000):
            snap = L2Snapshot(
                timestamp_ms=1_764_720_000_000 + i * 1500,
                bid_prices=(0.78, 0.77, 0.76),
                bid_sizes=(80.0, 120.0, 200.0),
                ask_prices=(0.80, 0.81, 0.82),
                ask_sizes=(60.0, 110.0, 180.0),
                spot_price=95500.0 + (i % 7) * 5.0,
            )
            t0 = time.perf_counter()
            sig = tracker.update_and_extract(snap, side="YES", strike_price=95000.0, secs_to_expiry=600.0)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            assert 0.01 <= sig.p_model <= 0.99
    finally:
        _gc.enable()
        if _was_tracing:
            _tm.start(10)

    p95 = float(np.percentile(latencies_ms, 95))
    assert p95 < 2.0, f"p95 latency {p95:.3f}ms exceeded 2.0ms budget"


def test_parquet_schema_converter_and_roundtrip(tmp_path: Path) -> None:
    # 1. Test heterogeneous column alias & integer-cent normalization
    raw = pd.DataFrame(
        {
            "ts": [1764720000, 1764720002],
            "ticker": ["KXBTC-15M-01", "KXBTC-15M-01"],
            "asset": ["BTC", "BTC"],
            "interval": ["15m", "15m"],
            "yes_bid": [78, 79],
            "yes_ask": [80, 81],
            "index_price": [95600.0, 95620.0],
            "strike": [95000.0, 95000.0],
            "tte_sec": [540.0, 538.0],
            "result": ["YES", "YES"],
        }
    )
    norm = normalize_l2_dataframe(raw, default_venue="kalshi")
    assert norm["yes_bid_p1"].iloc[0] == pytest.approx(0.78)
    assert norm["outcome"].iloc[0] == 1

    # 2. Test full Parquet write + load_trade_events_from_parquet round-trip
    pq_file = write_sample_l2_parquet(tmp_path / "sample_l2.parquet", n_markets=6, ticks_per_market=10)
    events = load_trade_events_from_parquet(str(pq_file))
    assert len(events) > 0
    assert {e.side for e in events}.issubset({"YES", "NO"})


def test_obi_weight_flip_changes_admission() -> None:
    """arXiv 2502.18625: the profitable imbalance sign is empirical. The same
    event must be admitted at one ob_weight and rejected at another."""
    ev = TradeEvent(1000, "MKT-OBI", "BTC", "15m", "YES", 78, 0.80, 96000.0,
                    95000.0, 0.0003, 600.0, 0.005, 0.42, 1, obi_l3=-0.8)
    base = dict(venue="polymarket_us", initial_equity=35.0, entry_min_cents=70,
                entry_max_cents=85, kelly_fraction=0.25, min_strike_z=1.0,
                vwm_drift_max=0.025, hurst_max=0.50, expiry_cutoff_mult=1.0)
    with_momentum = run_single_backtest([ev], SweepConfig(min_net_edge_cents=3.0, ob_weight=0.025, **base))
    contrarian = run_single_backtest([ev], SweepConfig(min_net_edge_cents=3.0, ob_weight=-0.025, **base))
    # obi=-0.8 aligned to YES: momentum weight keeps p low (rejected at a 3c
    # edge), the contrarian weight lifts p above the bar (admitted).
    assert with_momentum["trades"] == 0
    assert contrarian["trades"] == 1


def test_snapshot_5m_settlement_manipulation_guard() -> None:
    """arXiv 2606.31675: snapshot-settled 5m contracts carry settlement-time
    manipulation risk - never quote them; averaged-basis 5m stays tradable."""
    ev = TradeEvent(1000, "MKT-5M", "BTC", "5m", "YES", 78, 0.85, 96000.0,
                    95000.0, 0.0003, 240.0, 0.005, 0.42, 1)
    base = dict(venue="polymarket_us", initial_equity=35.0, entry_min_cents=70,
                entry_max_cents=85, kelly_fraction=0.25, min_strike_z=0.5,
                vwm_drift_max=0.05, hurst_max=0.60, expiry_cutoff_mult=0.2)
    snapshot = run_single_backtest([ev], SweepConfig(settlement_basis="snapshot", **base))
    averaged = run_single_backtest([ev], SweepConfig(settlement_basis="averaged", **base))
    assert snapshot["trades"] == 0
    assert averaged["trades"] == 1


def test_strike_z_is_dimensionless() -> None:
    """Beta's rejection diagnosis (2026-12-03): the old dollars-over-fractional
    z gave |z|~1e4 and degenerated the z gate into spot>strike. A 1% OTM
    distance at vol 3e-4/sqrt-s and 600s must land z near 1.36, gate-scale."""
    from tools.sweep_harness import compute_strike_z_score
    z = compute_strike_z_score("YES", 95950.0, 95000.0, 0.0003, 600.0)
    assert 0.5 < z < 3.0, f"z={z} not gate-scale"
    assert compute_strike_z_score("NO", 95000.0, 95950.0, 0.0003, 600.0) == pytest.approx(z)
    assert compute_strike_z_score("YES", 94000.0, 95000.0, 0.0003, 600.0) < 0


def test_obi_magnitude_matches_measured_effect() -> None:
    """aperiodic.io (Dec 2026, 210k bars, 2y BTC/ETH/SOL perps): bar-close
    imbalance predicts next-5m returns with a D10-D1 spread of ~1.3bps
    (hit 52.6% vs 49.7%), real but below taker fees; bar-average has zero
    power. The p_model coefficient must stay at the measured scale, not the
    original 2.5c."""
    from tools.microstructure_features import OBI_COEFF
    assert 0.0005 <= OBI_COEFF <= 0.005, OBI_COEFF
