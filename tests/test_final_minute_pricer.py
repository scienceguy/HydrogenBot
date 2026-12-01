from types import SimpleNamespace

import pytest

from scripts.final_minute_pricer import (
    final_minute_yes_probability,
    final_minute_yes_probability_from_cfb,
)


def test_hand_computed_locked_average_and_empty_window():
    # 59 prints at 110 sum to 6490. Even a final print of zero leaves the
    # average at 6490 / 60 = 108.166..., safely above the 100 strike.
    assert final_minute_yes_probability(
        strike=100.0,
        elapsed_sum=6490.0,
        n=59,
        current_brti=100.0,
        sigma_per_second=0.01,
    ) == 1.0

    # The last print must reach 100. With sigma=1, z=-0.5 and Phi(z) is
    # 0.3085375387..., which must not be rounded to 0.31.
    assert final_minute_yes_probability(
        strike=100.0,
        elapsed_sum=5900.0,
        n=59,
        current_brti=100.0,
        sigma_per_second=1.0,
    ) == pytest.approx(0.3085375387259869)

    assert final_minute_yes_probability(
        strike=100.0,
        elapsed_sum=0.0,
        n=0,
        current_brti=100.0,
        sigma_per_second=0.01,
    ) is None


def test_cfb_adapter_uses_current_window_and_rejects_invalid_windows():
    now_ms = 1_700_000_100_000
    now = now_ms / 1000.0
    current = {
        "value": 110.0,
        "window_size": 59,
        "window_start_ts_ms": now_ms - 58_000,
        "window_end_ts_exclusive": now_ms + 1000,
        "received_ts": now - 0.5,
    }
    payload = {
        "avg_60s_data": {
            "value": 999.0,
            "window_size": 60,
            "window_end_ts_exclusive": now_ms + 1000,
        },
        "last_60s_windowed_average_15min": current,
    }

    def client(window):
        return SimpleNamespace(
            get_cfb_averages=lambda index_id: {
                **payload,
                "last_60s_windowed_average_15min": window,
            },
            get_cfb_value=lambda index_id: 100.0,
        )

    # 59 * 110 = 6490 is already enough to settle above strike 100.
    assert final_minute_yes_probability_from_cfb(
        client(current), "BRTI", 100.0, 0.01, now=now
    ) == 1.0

    for changes in (
        {"window_size": 0},
        {"window_end_ts_exclusive": now_ms},
        {"received_ts": now - 2.01},
    ):
        assert final_minute_yes_probability_from_cfb(
            client({**current, **changes}), "BRTI", 100.0, 0.01, now=now
        ) is None

    trailing_only = SimpleNamespace(
        get_cfb_averages=lambda index_id: {"avg_60s_data": current},
        get_cfb_value=lambda index_id: 100.0,
    )
    assert final_minute_yes_probability_from_cfb(
        trailing_only, "BRTI", 100.0, 0.01, now=now
    ) is None


def test_cfb_adapter_uses_real_recorded_settlement_progress(monkeypatch):
    # These CFB dictionaries are verbatim from consecutive real rows for
    # KXBTC15M-26DEC010500-00 in collected/settlement/2026-12-01.jsonl.
    rows = [
        {
            "recv_ts": 1796119141.0571535,
            "brti_value": 60935.19,
            "avg_60s_data": {
                "value": "60932.57283333", "window_size": 60,
                "window_start_ts_ms": 1796119081000,
                "window_end_ts_exclusive": 1796119141000,
                "received_ts": 1796119141.099992,
            },
            "last_60s_windowed_average_15min": {
                "value": "60935.19000000", "window_size": 1,
                "window_start_ts_ms": 1796119140000,
                "window_end_ts_exclusive": 1796119141000,
                "received_ts": 1796119141.0999954,
            },
        },
        {
            "recv_ts": 1796119142.057242,
            "brti_value": 60929.12,
            "avg_60s_data": {
                "value": "60932.73666667", "window_size": 60,
                "window_start_ts_ms": 1796119082000,
                "window_end_ts_exclusive": 1796119142000,
                "received_ts": 1796119142.052285,
            },
            "last_60s_windowed_average_15min": {
                "value": "60932.15500000", "window_size": 2,
                "window_start_ts_ms": 1796119140000,
                "window_end_ts_exclusive": 1796119142000,
                "received_ts": 1796119142.0522876,
            },
        },
    ]
    calls = []
    monkeypatch.setattr(
        "scripts.final_minute_pricer.final_minute_yes_probability",
        lambda **kwargs: calls.append(kwargs) or 0.5,
    )

    for row in rows:
        client = SimpleNamespace(
            get_cfb_averages=lambda index_id, row=row: {
                "avg_60s_data": row["avg_60s_data"],
                "last_60s_windowed_average_15min":
                    row["last_60s_windowed_average_15min"],
            },
            get_cfb_value=lambda index_id, row=row: row["brti_value"],
        )
        assert final_minute_yes_probability_from_cfb(
            client, "BRTI", 60000.0, 0.01, now=row["recv_ts"]
        ) == 0.5

    assert [call["n"] for call in calls] == [1, 2]
    assert rows[0]["last_60s_windowed_average_15min"]["window_start_ts_ms"] == \
        rows[1]["last_60s_windowed_average_15min"]["window_start_ts_ms"]
    assert calls[0]["elapsed_sum"] == 60935.19
    assert calls[1]["elapsed_sum"] == 2 * 60932.155
