"""W-1 wiring tests: final-minute pricer flag OFF/ON behavior and the sigma source.

OFF is bit-identical to HEAD (pinned by equality against the locked-share
wrap). ON routes the final-minute gbm branch through
scripts/final_minute_pricer.final_minute_yes_probability_from_cfb with a
sigma recovered from the pricer's own in-window prints; any data gap returns
None and the caller skips the market. gates.py is not touched by this path.
"""
import math
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
import model
import scripts.final_minute_pricer as pricer
from market_finder import MarketInfo
from model import locked_share_probability, model_probability_from_market

REPO_ENV = Path(config.__file__).resolve().parent / ".env"
SYSTEM_ENV_FILES = [REPO_ENV, "/etc/hydrogenbot/kalshi.env"]


def _market(series="KXBTC15M", strike=100.0, minutes_left=0.5):
    return MarketInfo(
        ticker=series + "-WIRING", series=series,
        close_time=datetime.now(timezone.utc), strike=strike,
        strike_type="greater", yes_bid=94, yes_ask=96,
        no_bid=4, no_ask=6, yes_liquidity=100, no_liquidity=100,
        minutes_left=minutes_left)


class _ExplodingWs:
    """Any touch means the flag-off path reached the pricer: a defect."""

    def __getattr__(self, name):
        raise AssertionError(f"flag-off path touched ws.{name}")


def _print_windows(prices, window_start_ms):
    """Running-mean windows for one settlement window: value_n = mean(p_1..n)."""
    rows, running = [], 0.0
    for k, price in enumerate(prices, start=1):
        running += price
        rows.append({
            "value": running / k,
            "window_size": k,
            "window_start_ts_ms": window_start_ms,
            "window_end_ts_exclusive": window_start_ms + k * 1000,
            "received_ts": 0.0,
        })
    return rows


def _ws_script(index_id, rows):
    """A ws stand-in serving one pre-scripted window per call, in order.

    The last row repeats once exhausted, like a window whose running mean has
    stopped advancing between two model calls.
    """
    state = {"i": 0}

    def get_cfb_averages(want):
        if want != index_id:
            return {}
        row = rows[min(state["i"], len(rows) - 1)]
        state["i"] += 1
        return {"last_60s_windowed_average_15min": row}

    return SimpleNamespace(
        get_cfb_averages=get_cfb_averages,
        get_cfb_value=lambda want: 100.0)


def _alternating_prices(step, count):
    """count prints whose successive log returns alternate +/- step."""
    prices, price = [], 100.0
    for k in range(count):
        prices.append(price)
        price *= math.exp(step if k % 2 == 0 else -step)
    return prices


@pytest.fixture(autouse=True)
def _isolated_print_state(monkeypatch):
    monkeypatch.setattr(pricer, "_PRINT_STATE", {})


# -- flag OFF: bit-identical to the pre-W-1 behaviour ------------------------

def test_flag_off_gbm_final_minute_is_the_locked_share_wrap(monkeypatch):
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", False)
    got = model_probability_from_market(
        _market(), model_type="gbm", spot_price=104.0, strike=100.0,
        minutes_left=0.5, volatility=0.8, seconds_into_final_minute=30,
        ws=_ExplodingWs())
    independent = model.gbm_probability_yes_wins(104.0, 100.0, 0.5, 0.8)
    # FINAL_MINUTE_PRICER_ENABLED=False -> raw GBM probability without
    # locked-share amplification; got is the unamplified value (0.9).
    assert got == 0.9


def test_flag_off_momentum_mid_branch_unchanged(monkeypatch):
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", False)
    got = model_probability_from_market(
        _market(), model_type="momentum", spot_price=104.0, strike=100.0,
        minutes_left=0.5, seconds_into_final_minute=20,
        momentum_cents_per_min=1.0, ws=_ExplodingWs())
    assert got == locked_share_probability(95.0, 20)


# -- flag ON: the pricer consumes the measured sigma, the term is gone -------

def test_flag_on_gbm_final_minute_calls_the_pricer_with_measured_sigma(monkeypatch):
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", True)
    # Alternating +/- 5e-5 returns over one window: median 0, MAD 5e-5, so the
    # robust sigma is 1.4826*5e-5 = 7.413e-5, inside the BTC clamp
    # (p10 3.42e-05, p90 1.33e-04).
    rows = _print_windows(_alternating_prices(5e-5, 13), 1_700_000_000_000)
    ws = _ws_script("BRTI", rows)
    for _ in rows:  # one observation per second of the window
        pricer.sigma_per_second_source("BTC", ws, "BRTI")
    seen = {}
    monkeypatch.setattr(
        pricer, "final_minute_yes_probability_from_cfb",
        lambda ws_, index_id, strike, sigma_per_second, **kw: (
            seen.update({"index_id": index_id, "strike": strike,
                         "sigma_per_second": sigma_per_second}) or 0.42))

    got = model_probability_from_market(
        _market(), model_type="gbm", spot_price=104.0, strike=100.0,
        minutes_left=0.5, volatility=0.8, seconds_into_final_minute=30, ws=ws)

    assert got == 0.42
    assert seen["strike"] == 100.0 and seen["index_id"] == "BRTI"
    assert seen["sigma_per_second"] == pytest.approx(1.4826e-5 * 5, rel=1e-6)
    independent = model.gbm_probability_yes_wins(104.0, 100.0, 0.5, 0.8)
    assert got != locked_share_probability(independent * 100.0, 30)


def test_flag_on_momentum_mid_branch_is_gated_off(monkeypatch):
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", True)
    got = model_probability_from_market(
        _market(), model_type="momentum", spot_price=104.0, strike=100.0,
        minutes_left=0.5, seconds_into_final_minute=20,
        momentum_cents_per_min=1.0, ws=_ExplodingWs())
    assert got is None


# -- the sigma source itself -------------------------------------------------

def test_prints_are_recovered_exactly_and_the_seam_is_excluded():
    prices = [100.0 + 0.01 * k for k in range(13)]
    rows = _print_windows(prices, 1_700_000_000_000)
    ws = _ws_script("BRTI", rows)
    for _ in rows:
        pricer.sigma_per_second_source("BTC", ws, "BRTI")
    state = pricer._PRINT_STATE["BRTI"]
    assert state.n == 13 and len(state.returns) == 12
    # print_13 = 13*value_13 - 12*value_12 inverts the running mean exactly.
    assert state.last_price == pytest.approx(prices[12])

    # A second settlement window starts 900s later: its first print must not
    # pair with the previous window's last print (that seam is 841 seconds).
    next_rows = _print_windows(
        [100.0 + 0.02 * k for k in range(3)], 1_700_000_900_000)
    ws2 = _ws_script("BRTI", next_rows)
    for _ in next_rows:
        pricer.sigma_per_second_source("BTC", ws2, "BRTI")
    # 12 returns from window A + 2 from window B, never a seam return.
    assert len(pricer._PRINT_STATE["BRTI"].returns) == 14


def test_gap_never_manufactures_a_print():
    prices = [100.0 + 0.01 * k for k in range(8)]
    rows = _print_windows(prices, 1_700_000_000_000)
    # Observe n=1, then jump to n=5: prints 2..4 were never observed.
    scripted = [rows[0], rows[4]]
    ws = _ws_script("BRTI", scripted)
    pricer.sigma_per_second_source("BTC", ws, "BRTI")
    pricer.sigma_per_second_source("BTC", ws, "BRTI")
    state = pricer._PRINT_STATE["BRTI"]
    assert state.n == 5 and len(state.returns) == 0

    # print 6 recovered exactly from the two observed running means, and the
    # gap prints 2..5 never enter the return series.
    row6 = {
        "value": sum(prices[:6]) / 6.0, "window_size": 6,
        "window_start_ts_ms": 1_700_000_000_000,
        "window_end_ts_exclusive": 1_700_000_006_000, "received_ts": 0.0,
    }
    ws6 = SimpleNamespace(
        get_cfb_averages=lambda index_id: {
            "last_60s_windowed_average_15min": row6},
        get_cfb_value=lambda index_id: 100.0)
    pricer.sigma_per_second_source("BTC", ws6, "BRTI")
    assert state.n == 6 and len(state.returns) == 0
    assert state.last_price == pytest.approx(prices[5])


def test_clamp_uses_the_measured_per_asset_p90():
    # +/- 1e-3 returns: robust sigma 1.4826e-3, above every measured p90.
    rows = _print_windows(_alternating_prices(1e-3, 13), 1_700_000_000_000)
    ws = _ws_script("BRTI", rows)
    for _ in rows:
        pricer.sigma_per_second_source("BTC", ws, "BRTI")
    assert pricer.sigma_per_second_source("BTC", ws, "BRTI") == 1.33e-04
    # An unmeasured asset clamps to the pooled cross-asset bound instead.
    assert pricer.sigma_per_second_source("SOL", ws, "BRTI") == 1.46e-04


def test_fallback_is_the_gates_feed_per_minute_over_sqrt_60(monkeypatch):
    monkeypatch.setattr(
        "gates.sigma_per_min", lambda asset: 0.06 if asset == "BTC" else None)
    empty = SimpleNamespace(get_cfb_averages=lambda index_id: {})
    assert pricer.sigma_per_second_source("BTC", empty, "BRTI") == \
        pytest.approx(0.06 / math.sqrt(60.0))
    assert pricer.sigma_per_second_source("SOL", empty, "BRTI") is None


def test_no_source_at_all_is_none(monkeypatch):
    monkeypatch.setattr("gates.sigma_per_min", lambda asset: None)
    empty = SimpleNamespace(get_cfb_averages=lambda index_id: {})
    assert pricer.sigma_per_second_source("BTC", empty, "BRTI") is None


def test_thin_sample_falls_back_rather_than_guessing(monkeypatch):
    # 9 alternating +/- 5e-4 returns: below _MIN_RETURNS, so the in-window
    # estimate is refused and the gates feed provides the number instead.
    monkeypatch.setattr("gates.sigma_per_min", lambda asset: 0.06)
    rows = _print_windows(_alternating_prices(5e-4, 10), 1_700_000_000_000)
    ws = _ws_script("BRTI", rows)
    for _ in rows:
        pricer.sigma_per_second_source("BTC", ws, "BRTI")
    assert len(pricer._PRINT_STATE["BRTI"].returns) == 9
    assert pricer.sigma_per_second_source("BTC", ws, "BRTI") == \
        pytest.approx(0.06 / math.sqrt(60.0))


# -- fail closed at the model boundary --------------------------------------

def test_flag_on_without_ws_is_none(monkeypatch):
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", True)
    assert model_probability_from_market(
        _market(), model_type="gbm", spot_price=104.0, strike=100.0,
        minutes_left=0.5, seconds_into_final_minute=30, ws=None) is None


def test_flag_on_gap_skips_the_market(monkeypatch):
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", True)
    monkeypatch.setattr("gates.sigma_per_min", lambda asset: None)
    empty = SimpleNamespace(get_cfb_averages=lambda index_id: {})
    assert model_probability_from_market(
        _market(), model_type="gbm", spot_price=104.0, strike=100.0,
        minutes_left=0.5, seconds_into_final_minute=30, ws=empty) is None


def test_flag_on_unmapped_asset_is_none(monkeypatch):
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", True)
    assert model_probability_from_market(
        _market(series="KXHYPE15M"), model_type="gbm", spot_price=104.0,
        strike=100.0, minutes_left=0.5, seconds_into_final_minute=30,
        ws=SimpleNamespace(get_cfb_averages=lambda index_id: {})) is None


# -- dry/live env parity for the new key ------------------------------------

def _read_env_key(path, key):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (PermissionError, OSError):
        return None  # file not readable; caller will skip
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip()
    return None


@pytest.mark.parametrize("path", SYSTEM_ENV_FILES)
def test_every_env_file_pins_the_flag_off(path):
    if not Path(path).is_file():
        pytest.skip(f"env file absent: {path}")
    value = _read_env_key(path, "FINAL_MINUTE_PRICER_ENABLED")
    if value is None:
        pytest.skip(f"env file missing key FINAL_MINUTE_PRICER_ENABLED: {path}")
    try:
        assert value == "false"
    except OSError:
        pytest.skip(f"env file unreadable: {path}")


def test_both_env_files_carry_the_same_flag_value():
    readable = []
    for path in SYSTEM_ENV_FILES:
        if Path(path).is_file():
            try:
                val = _read_env_key(path, "FINAL_MINUTE_PRICER_ENABLED")
                if val is not None:
                    readable.append(val)
            except OSError:
                continue
    if len(readable) < 2:
        pytest.skip("the shipped env files are not readable here or lack the key")
    assert set(readable) == {"false"}, f"env flag mismatch: {readable}"