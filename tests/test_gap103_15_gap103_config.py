"""GAP103-15: extended audit tests for config.py.

DRY-only: monkeypatched config attributes / environment, no live keys,
network, or services. Extends GAP48-20 / test_config.py / test_live_risk_floors.py
with the invariant surface they leave open:

- validate_bands(): per-asset ATR hurdles (all nine), every non-positive gate
  bound, momentum/KL/model/ask/prob/spread/position/Kelly/loss-limit bounds,
  the bootstrap <= PER_TRADE_PCT cross-guard (including its 1e-12 epsilon),
  and the CASH_FLOOR_PCT + EXPOSURE_CEILING_PCT == 1.0 boundary.
- validate_live_risk_floors(): exact-reference boundary pass, one-ULP
  violations, non-finite fail-closed (NaN/inf), reference parser tolerance
  (comments/blank/non-live/2-field/4-field lines, whitespace-stripped
  fields), empty live rows, and a reference path that is a directory.
- validate_credentials(): empty KALSHI_PRIVATE_KEY string and a key file
  path that points nowhere.
- validate_dry_run(): the refusal paths log an actionable error.
- config_hash(): secret-named and _LOG_FILE-named globals are excluded,
  a trading global changes the hash.

No RED expected: every assertion pins documented or currently observed
behavior; the suite runs through the locked runner before any commit.
"""

from __future__ import annotations

import logging

import pytest

import config


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _bands_error(monkeypatch, **overrides) -> str:
    """Patch config attrs, call validate_bands, return the ValueError text."""
    for k, v in overrides.items():
        monkeypatch.setattr(config, k, v)
    with pytest.raises(ValueError) as ei:
        config.validate_bands()
    return str(ei.value)


def _bands_ok(monkeypatch, **overrides) -> None:
    """Patch config attrs, call validate_bands; must not raise."""
    for k, v in overrides.items():
        monkeypatch.setattr(config, k, v)
    assert config.validate_bands() is None


# ---------------------------------------------------------------------------
# validate_bands: per-asset ATR hurdles
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "asset",
    ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE", "ZEC", "NEAR"],
)
def test_atr_hurdle_zero_raises(monkeypatch, asset):
    msg = _bands_error(monkeypatch, **{f"GATES_ATR_HURDLE_{asset}": 0.0})
    assert f"GATES_ATR_HURDLE_{asset}" in msg
    assert "must be > 0" in msg


def test_atr_lookback_zero_raises(monkeypatch):
    msg = _bands_error(monkeypatch, GATES_ATR_LOOKBACK=0)
    assert "GATES_ATR_LOOKBACK" in msg and "must be >= 2" in msg


def test_atr_lookback_two_passes(monkeypatch):
    _bands_ok(monkeypatch, GATES_ATR_LOOKBACK=2)


# ---------------------------------------------------------------------------
# validate_bands: non-positive gate bounds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "attr",
    [
        "GATES_MIN_EDGE",
        "GATES_HIGH_GAMMA_MINUTES",
        "GATES_MOMENTUM_MIN_CHANGE_5M",
        "GATES_MOMENTUM_MIN_VELOCITY_1M",
        "GATES_MAX_BOOK_AGE_SECONDS",
        "GATES_MAX_SPOT_AGE_SECONDS",
        "MIN_DEPTH_CONTRACTS",
    ],
)
def test_non_positive_gates_raise(monkeypatch, attr):
    msg = _bands_error(monkeypatch, **{attr: -1})
    assert attr in msg and "must be >= 0" in msg


@pytest.mark.parametrize(
    "attr",
    [
        "GATES_MIN_EDGE",
        "GATES_HIGH_GAMMA_MINUTES",
        "GATES_MOMENTUM_MIN_CHANGE_5M",
        "GATES_MOMENTUM_MIN_VELOCITY_1M",
        "GATES_MAX_BOOK_AGE_SECONDS",
        "GATES_MAX_SPOT_AGE_SECONDS",
        "MIN_DEPTH_CONTRACTS",
    ],
)
def test_zero_gate_boundaries_pass(monkeypatch, attr):
    _bands_ok(monkeypatch, **{attr: 0})


# ---------------------------------------------------------------------------
# validate_bands: momentum boost / KL thresholds / model prob / ask max
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [-0.1, 1.01])
def test_momentum_boost_out_of_range_raises(monkeypatch, value):
    msg = _bands_error(monkeypatch, GATES_MOMENTUM_BOOST_Q=value)
    assert "GATES_MOMENTUM_BOOST_Q" in msg and "must be in [0, 1]" in msg


@pytest.mark.parametrize("value", [0.0, 1.0])
def test_momentum_boost_boundaries_pass(monkeypatch, value):
    _bands_ok(monkeypatch, GATES_MOMENTUM_BOOST_Q=value)


@pytest.mark.parametrize("attr", ["GATES_KL_ARB_THRESHOLD", "GATES_KL_WATCH_THRESHOLD"])
def test_kl_threshold_negative_raises(monkeypatch, attr):
    msg = _bands_error(monkeypatch, **{attr: -1})
    assert attr in msg and "must be >= 0" in msg


def test_kl_watch_equal_arb_raises(monkeypatch):
    msg = _bands_error(
        monkeypatch,
        GATES_KL_WATCH_THRESHOLD=0.5,
        GATES_KL_ARB_THRESHOLD=0.5,
    )
    assert "GATES_KL_WATCH_THRESHOLD" in msg and "must be <" in msg


@pytest.mark.parametrize("value", [-0.1, 1.01])
def test_model_prob_out_of_range_raises(monkeypatch, value):
    msg = _bands_error(monkeypatch, MODEL_PROB_MIN=value)
    assert "MODEL_PROB_MIN" in msg and "must be in [0, 1]" in msg


@pytest.mark.parametrize("value", [0.0, 1.0])
def test_model_prob_boundaries_pass(monkeypatch, value):
    _bands_ok(monkeypatch, MODEL_PROB_MIN=value)


@pytest.mark.parametrize("value", [0, 100])
def test_entry_ask_max_out_of_range_raises(monkeypatch, value):
    msg = _bands_error(monkeypatch, ENTRY_ASK_MAX_CENTS=value)
    assert "ENTRY_ASK_MAX_CENTS" in msg and "must be in [1, 99]" in msg


@pytest.mark.parametrize("value", [1, 99])
def test_entry_ask_max_boundaries_pass(monkeypatch, value):
    _bands_ok(monkeypatch, ENTRY_ASK_MAX_CENTS=value)


# ---------------------------------------------------------------------------
# validate_bands: time/TTL/loss/position/Kelly/spread bounds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "attr,value,needle",
    [
        ("LLM_VERDICT_TTL_SECONDS", 0, "must be > 0"),
        ("SPOT_TICK_RECORD_SECONDS", -1, "must be > 0"),
        ("POLY_DAILY_LOSS_LIMIT_PCT", 0, "must be in (0, 1]"),
        ("POLY_DAILY_LOSS_LIMIT_PCT", 1.01, "must be in (0, 1]"),
        ("DAILY_LOSS_LIMIT_PCT", 0, "must be in (0, 1]"),
        ("DAILY_LOSS_LIMIT_PCT", 1.01, "must be in (0, 1]"),
        ("MAX_POSITION_PER_TICKER_PCT", 0, "must be in (0, 1]"),
        ("MAX_POSITION_TOTAL_PCT", 1.01, "must be in (0, 1]"),
        ("KELLY_FRACTION", 0, "must be in (0, 1]"),
        ("MIN_EV_EDGE_PCT", -0.1, "must be in [0, 1]"),
        ("MIN_ROI_PCT", 1.01, "must be in [0, 1]"),
        ("MAX_SPREAD_CENTS", 0, "must be in (0, 100)"),
        ("MAX_SPREAD_CENTS", 100, "must be in (0, 100)"),
        ("BOOTSTRAP_BALANCE_THRESHOLD", 0, "must be > 0"),
    ],
)
def test_assorted_bounds_raise(monkeypatch, attr, value, needle):
    msg = _bands_error(monkeypatch, **{attr: value})
    assert attr in msg and needle in msg


@pytest.mark.parametrize(
    "attr,value",
    [
        ("LLM_VERDICT_TTL_SECONDS", 0.5),
        ("SPOT_TICK_RECORD_SECONDS", 0.5),
        ("POLY_DAILY_LOSS_LIMIT_PCT", 1.0),
        ("DAILY_LOSS_LIMIT_PCT", 1.0),
        ("MAX_POSITION_PER_TICKER_PCT", 1.0),
        ("MAX_POSITION_TOTAL_PCT", 1.0),
        ("KELLY_FRACTION", 1.0),
        ("MIN_EV_EDGE_PCT", 0.0),
        ("MIN_ROI_PCT", 0.0),
        ("MAX_SPREAD_CENTS", 1),
        ("MAX_SPREAD_CENTS", 99),
        ("BOOTSTRAP_BALANCE_THRESHOLD", 1e-9),
    ],
)
def test_assorted_boundaries_pass(monkeypatch, attr, value):
    _bands_ok(monkeypatch, **{attr: value})


def test_entry_window_boundary_passes(monkeypatch):
    _bands_ok(monkeypatch, ENTRY_WINDOW_START_MIN=0, ENTRY_WINDOW_END_MIN=1)


def test_entry_window_zero_to_zero_raises(monkeypatch):
    msg = _bands_error(
        monkeypatch, ENTRY_WINDOW_START_MIN=0, ENTRY_WINDOW_END_MIN=0)
    assert "ENTRY_WINDOW_START_MIN" in msg and "Empty entry window" in msg


# ---------------------------------------------------------------------------
# validate_bands: bootstrap cross-guard and cash/exposure boundary
# ---------------------------------------------------------------------------

def test_bootstrap_fraction_equal_per_trade_passes(monkeypatch):
    _bands_ok(
        monkeypatch,
        BOOTSTRAP_MAX_FRACTION=0.0018,
        PER_TRADE_PCT=0.0018,
    )


def test_bootstrap_fraction_above_per_trade_raises(monkeypatch):
    msg = _bands_error(
        monkeypatch,
        BOOTSTRAP_MAX_FRACTION=0.5,
        PER_TRADE_PCT=0.0018,
    )
    assert "BOOTSTRAP_MAX_FRACTION" in msg
    assert "PER_TRADE_PCT" in msg and "must be <=" in msg


def test_bootstrap_fraction_within_epsilon_passes(monkeypatch):
    _bands_ok(
        monkeypatch,
        BOOTSTRAP_MAX_FRACTION=0.0018 + 5e-13,
        PER_TRADE_PCT=0.0018,
    )


def test_cash_exposure_sum_exactly_one_passes(monkeypatch):
    _bands_ok(
        monkeypatch,
        CASH_FLOOR_PCT=0.5,
        EXPOSURE_CEILING_PCT=0.5,
    )


def test_cash_exposure_sum_inside_epsilon_passes(monkeypatch):
    _bands_ok(
        monkeypatch,
        CASH_FLOOR_PCT=0.5,
        EXPOSURE_CEILING_PCT=0.5 + 1e-12,
    )


def test_cash_exposure_sum_over_one_raises(monkeypatch):
    msg = _bands_error(
        monkeypatch,
        CASH_FLOOR_PCT=0.6,
        EXPOSURE_CEILING_PCT=0.5,
    )
    assert "CASH_FLOOR_PCT" in msg and "EXPOSURE_CEILING_PCT" in msg
    assert "> 1.0" in msg


def test_multiple_new_invariants_reported_together(monkeypatch):
    msg = _bands_error(
        monkeypatch,
        GATES_MIN_EDGE=-0.1,
        MODEL_PROB_MIN=1.01,
        MIN_DEPTH_CONTRACTS=-1,
    )
    assert "GATES_MIN_EDGE" in msg
    assert "MODEL_PROB_MIN" in msg
    assert "MIN_DEPTH_CONTRACTS" in msg


# ---------------------------------------------------------------------------
# validate_live_risk_floors: boundaries and reference parsing
# ---------------------------------------------------------------------------

BASE_FLOORS = {
    "PER_TRADE_PCT": 0.0018,
    "BOOTSTRAP_MAX_FRACTION": 0.0018,
    "MIN_EV_EDGE_PCT": 0.05,
    "GATES_MIN_CUSHION_Z": 0.5,
    "MAX_TRADE_RISK_DOLLARS": 50.0,
}


def _write_live_ref(monkeypatch, tmp_path, text: str) -> None:
    ref = tmp_path / "deploy" / "config-fingerprint.references"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(text)
    monkeypatch.setattr(config, "__file__", str(tmp_path / "config.py"))


def _floors_text(overrides=None) -> str:
    vals = dict(BASE_FLOORS)
    if overrides:
        vals.update(overrides)
    return "".join(f"live\t{k}\t{v}\n" for k, v in vals.items())


def _set_floors(monkeypatch, overrides) -> None:
    for k, v in overrides.items():
        monkeypatch.setattr(config, k, v)


def _live_floor_case(monkeypatch, tmp_path, current, ref):
    monkeypatch.setattr(config, "DRY_RUN", False)
    _set_floors(monkeypatch, current)
    _write_live_ref(monkeypatch, tmp_path, _floors_text(ref))


def test_live_floors_equal_reference_pass(monkeypatch, tmp_path):
    _live_floor_case(monkeypatch, tmp_path, BASE_FLOORS, BASE_FLOORS)
    assert config.validate_live_risk_floors() is None


def test_live_per_trade_one_ulp_above_reference_raises(monkeypatch, tmp_path):
    current = dict(BASE_FLOORS)
    current["PER_TRADE_PCT"] = 0.0018 + 1e-9
    _live_floor_case(monkeypatch, tmp_path, current, BASE_FLOORS)
    with pytest.raises(ValueError) as ei:
        config.validate_live_risk_floors()
    msg = str(ei.value)
    assert "PER_TRADE_PCT" in msg and "exceeds reference" in msg


def test_live_min_ev_one_ulp_below_reference_raises(monkeypatch, tmp_path):
    current = dict(BASE_FLOORS)
    current["MIN_EV_EDGE_PCT"] = 0.05 - 1e-9
    _live_floor_case(monkeypatch, tmp_path, current, BASE_FLOORS)
    with pytest.raises(ValueError) as ei:
        config.validate_live_risk_floors()
    msg = str(ei.value)
    assert "MIN_EV_EDGE_PCT" in msg and "below reference" in msg


def test_live_nan_min_ev_raises_non_finite(monkeypatch, tmp_path):
    current = dict(BASE_FLOORS)
    current["MIN_EV_EDGE_PCT"] = float("nan")
    _live_floor_case(monkeypatch, tmp_path, current, BASE_FLOORS)
    with pytest.raises(ValueError) as ei:
        config.validate_live_risk_floors()
    assert "non-finite" in str(ei.value)


def test_live_inf_max_trade_risk_raises(monkeypatch, tmp_path):
    current = dict(BASE_FLOORS)
    current["MAX_TRADE_RISK_DOLLARS"] = float("inf")
    _live_floor_case(monkeypatch, tmp_path, current, BASE_FLOORS)
    with pytest.raises(ValueError) as ei:
        config.validate_live_risk_floors()
    assert "MAX_TRADE_RISK_DOLLARS" in str(ei.value)


def test_live_reference_ignores_comments_blank_and_malformed_lines(
    monkeypatch, tmp_path,
):
    text = (
        "# live risk floor reference\n"
        "\n"
        "staging\tPER_TRADE_PCT\t0.9\n"          # not live -> ignored
        "live\tPER_TRADE_PCT\t0.0018\n"
        "live\tBOOTSTRAP_MAX_FRACTION\t0.0018\n"
        "live\tMIN_EV_EDGE_PCT\t0.05\n"
        "live\tGATES_MIN_CUSHION_Z\t0.5\n"
        "live\tMAX_TRADE_RISK_DOLLARS\t50.0\n"
        "live\tMIN_EV_EDGE_PCT\n"                 # 2 fields -> skipped
        "live\tMAX_TRADE_RISK_DOLLARS\t50.0\textra\n"  # 4 fields -> skipped
        "   \n"
    )
    monkeypatch.setattr(config, "DRY_RUN", False)
    _set_floors(monkeypatch, BASE_FLOORS)
    _write_live_ref(monkeypatch, tmp_path, text)
    assert config.validate_live_risk_floors() is None


def test_live_reference_fields_are_stripped(monkeypatch, tmp_path):
    text = (
        " live \t PER_TRADE_PCT \t 0.0018 \n"
        " live \t BOOTSTRAP_MAX_FRACTION \t 0.0018 \n"
        " live \t MIN_EV_EDGE_PCT \t 0.05 \n"
        " live \t GATES_MIN_CUSHION_Z \t 0.5 \n"
        " live \t MAX_TRADE_RISK_DOLLARS \t 50.0 \n"
    )
    monkeypatch.setattr(config, "DRY_RUN", False)
    _set_floors(monkeypatch, BASE_FLOORS)
    _write_live_ref(monkeypatch, tmp_path, text)
    assert config.validate_live_risk_floors() is None


def test_live_reference_with_no_live_rows_raises(monkeypatch, tmp_path):
    text = "# only comments\nstaging\tPER_TRADE_PCT\t0.0018\nlive\tMIN_EV_EDGE_PCT\n"
    monkeypatch.setattr(config, "DRY_RUN", False)
    _set_floors(monkeypatch, BASE_FLOORS)
    _write_live_ref(monkeypatch, tmp_path, text)
    with pytest.raises(ValueError) as ei:
        config.validate_live_risk_floors()
    assert "no live rows" in str(ei.value)


def test_live_reference_path_is_directory_raises(monkeypatch, tmp_path):
    ref = tmp_path / "deploy" / "config-fingerprint.references"
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.mkdir()
    monkeypatch.setattr(config, "__file__", str(tmp_path / "config.py"))
    monkeypatch.setattr(config, "DRY_RUN", False)
    with pytest.raises(ValueError) as ei:
        config.validate_live_risk_floors()
    assert "missing" in str(ei.value)


def test_live_dry_run_exempt_even_with_missing_reference(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "__file__", str(tmp_path / "config.py"))
    assert config.validate_live_risk_floors() is None


# ---------------------------------------------------------------------------
# validate_credentials: private-key string and key-file path edges
# ---------------------------------------------------------------------------

def test_validate_credentials_empty_private_key_string_raises(monkeypatch):
    monkeypatch.setattr(config, "KALSHI_KEY_ID", "kid")
    monkeypatch.setattr(config, "KALSHI_PRIVATE_KEY_CONTENT", "")
    monkeypatch.setattr(config, "KALSHI_KEY_FILE", "")
    with pytest.raises(ValueError) as ei:
        config.validate_credentials()
    assert "No Kalshi private key" in str(ei.value)


def test_validate_credentials_missing_key_file_path_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "KALSHI_KEY_ID", "kid")
    monkeypatch.setattr(config, "KALSHI_PRIVATE_KEY_CONTENT", "pem")
    monkeypatch.setattr(
        config, "KALSHI_KEY_FILE", str(tmp_path / "does-not-exist.pem"))
    with pytest.raises(ValueError) as ei:
        config.validate_credentials()
    msg = str(ei.value)
    assert "KALSHI_KEY_FILE" in msg and "does not exist" in msg


# ---------------------------------------------------------------------------
# validate_dry_run: refusal paths log an actionable error
# ---------------------------------------------------------------------------

def test_validate_dry_run_logs_missing_live_flag_error(monkeypatch, caplog):
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.delenv("KALSHI_CONFIRM_LIVE", raising=False)
    caplog.set_level(logging.ERROR)
    assert config.validate_dry_run(live_explicit=False) is False
    assert "--live was not passed" in caplog.text


def test_validate_dry_run_logs_missing_confirm_error(monkeypatch, caplog):
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.delenv("KALSHI_CONFIRM_LIVE", raising=False)
    caplog.set_level(logging.ERROR)
    assert config.validate_dry_run(live_explicit=True) is False
    assert "KALSHI_CONFIRM_LIVE" in caplog.text


# ---------------------------------------------------------------------------
# config_hash: global exclusions and sensitivity
# ---------------------------------------------------------------------------

def test_config_hash_ignores_secret_named_globals(monkeypatch):
    before = config.config_hash()
    monkeypatch.setattr(config, "FAKE_SECRET_TOKEN", "abc", raising=False)
    monkeypatch.setattr(config, "FAKE_PASSWORD_X", "abc", raising=False)
    monkeypatch.setattr(config, "FAKE_CREDENTIAL_Y", "abc", raising=False)
    assert config.config_hash() == before


def test_config_hash_ignores_log_file_globals(monkeypatch):
    before = config.config_hash()
    monkeypatch.setattr(
        config, "FAKE_STATE_LOG_FILE", "/tmp/x.log", raising=False)
    assert config.config_hash() == before


def test_config_hash_changes_on_trading_global(monkeypatch):
    before = config.config_hash()
    monkeypatch.setattr(config, "FAKE_TRADE_SETTING", 1, raising=False)
    assert config.config_hash() != before