#!/usr/bin/env python3
"""
GAP110-22: DRY-only fourth-pass edge audit of config.py.

Existing suites (test_config.py, test_gap64_01_gap64_config.py) cover:
  * _env_bool: recognized/unrecognized/unset values, default fallback
  * validate_config_parity: dry/live match/mismatch/missing/stripped/case-sensitive
  * config_hash: 16-hex, stability, DRY_RUN exclusion, key-named global exclusion
  * validate_credentials: complete/missing/empty/xfail whitespace/empty-key-file
  * validate_bands: exit take-profit reachability warnings
  * validate_pnl_reconcile: interval > 0, tolerance >= 0
  * _default_allow_no_buys: NO_ONLY/DRY_RUN/env combinations
  * Band defaults: ENTRY_BAND_MIN==MIN_YES_PRICE_CENTS==80, MAX==99
  * Entry window defaults: 12.5-14.8
  * Stale-comment source check

New coverage (gaps):
  * _env_float/_env_int/_env_str: invalid/empty/negative/huge/nan/inf/whitespace
  * _env_bool: inline comments, case insensitivity
  * validate_bands: band inversion, entry window, cash/exposure sum, ATR hurdle,
    lookback, min edge, MODEL_PROB_MIN range, ENTRY_ASK_MAX_CENTS range,
    LLM_VERDICT_TTL_SECONDS, POLY_DAILY_LOSS_LIMIT_PCT, KELLY_FRACTION,
    MIN_EV_EDGE_PCT, MAX_SPREAD_CENTS, BOOTSTRAP_MAX_FRACTION > PER_TRADE_PCT,
    MODEL_MIN_EDGE_CENTS <= 0 live
  * validate_dry_run: DRY_RUN=False without --live, live without confirm, OK case
  * validate_live_risk_floors: missing file/keys/malformed values, per-trade-pct
    > ref, min-ev-edge < ref, max-trade-risk > 50, non-finite, dry-run early return
  * config_hash: excludes KEY/SECRET/TOKEN/PASSWORD/CREDENTIAL and None values,
    includes list/dict values
  * validate_kalshi_base_url: valid/invalid/allow-flag-warn
  * LOG_LEVEL / N8N_BASE_URL defaults

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import importlib
import logging
import math
from pathlib import Path
from unittest.mock import patch

import config as config_module
import pytest


def _reload_with(monkeypatch, **env):
    """Set env vars (monkeypatch auto-restores) and reload config. Only use for
    values that are VALID at module import (invalid values crash the reload)."""
    for key, val in env.items():
        if val is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, val)
    importlib.reload(config_module)
    return config_module


# ---------------------------------------------------------------------------
# _env_float / _env_int / _env_str edge cases
# (read os.environ at call time -> no reload needed for invalid values)
# ---------------------------------------------------------------------------


class TestEnvFloatEdgeCases:
    def test_invalid_float_raises(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_HURDLE", "not_a_float")
        with pytest.raises(ValueError, match="Invalid float value for GATES_ATR_HURDLE"):
            config_module._env_float("GATES_ATR_HURDLE", 1.0)

    def test_empty_float_returns_default(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_HURDLE", "")
        assert config_module._env_float("GATES_ATR_HURDLE", 1.0) == 1.0

    def test_negative_float(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_HURDLE", "-1.5")
        assert config_module._env_float("GATES_ATR_HURDLE", 1.0) == -1.5

    def test_huge_float(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_HURDLE", "1e300")
        assert config_module._env_float("GATES_ATR_HURDLE", 1.0) == 1e300

    def test_nan_string_parses(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_HURDLE", "nan")
        assert math.isnan(config_module._env_float("GATES_ATR_HURDLE", 1.0))

    def test_inf_string_parses(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_HURDLE", "inf")
        assert math.isinf(config_module._env_float("GATES_ATR_HURDLE", 1.0))

    def test_whitespace_float_raises(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_HURDLE", "   ")
        with pytest.raises(ValueError):
            config_module._env_float("GATES_ATR_HURDLE", 1.0)


class TestEnvIntEdgeCases:
    def test_invalid_int_raises(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_LOOKBACK", "not_an_int")
        with pytest.raises(ValueError, match="Invalid int value for GATES_ATR_LOOKBACK"):
            config_module._env_int("GATES_ATR_LOOKBACK", 14)

    def test_empty_int_returns_default(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_LOOKBACK", "")
        assert config_module._env_int("GATES_ATR_LOOKBACK", 14) == 14

    def test_float_string_int_raises(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_LOOKBACK", "3.5")
        with pytest.raises(ValueError):
            config_module._env_int("GATES_ATR_LOOKBACK", 14)

    def test_negative_int(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_LOOKBACK", "-5")
        assert config_module._env_int("GATES_ATR_LOOKBACK", 14) == -5

    def test_huge_int(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_LOOKBACK", "999999")
        assert config_module._env_int("GATES_ATR_LOOKBACK", 14) == 999999

    def test_whitespace_int_raises(self, monkeypatch):
        monkeypatch.setenv("GATES_ATR_LOOKBACK", "   ")
        with pytest.raises(ValueError):
            config_module._env_int("GATES_ATR_LOOKBACK", 14)


class TestEnvStrEdgeCases:
    def test_env_str_empty_returns_default(self, monkeypatch):
        monkeypatch.setenv("N8N_BASE_URL", "")
        assert config_module._env_str("N8N_BASE_URL", "http://default") == "http://default"

    def test_env_str_actual_value(self, monkeypatch):
        monkeypatch.setenv("N8N_BASE_URL", "http://custom:9999")
        assert config_module._env_str("N8N_BASE_URL", "http://default") == "http://custom:9999"


class TestEnvBoolEdgeCases:
    def test_env_bool_inline_comment(self, monkeypatch):
        cfg = _reload_with(monkeypatch, DRY_RUN="true # enabled for testing")
        assert cfg.DRY_RUN is True

    def test_env_bool_case_insensitive(self, monkeypatch):
        cfg = _reload_with(monkeypatch, DRY_RUN="TRUE")
        assert cfg.DRY_RUN is True
        cfg = _reload_with(monkeypatch, DRY_RUN="True")
        assert cfg.DRY_RUN is True
        cfg = _reload_with(monkeypatch, DRY_RUN="Yes")
        assert cfg.DRY_RUN is True

    def test_env_bool_off_variant(self, monkeypatch):
        cfg = _reload_with(monkeypatch, DRY_RUN="off")
        assert cfg.DRY_RUN is False


# ---------------------------------------------------------------------------
# validate_bands edge cases
# ---------------------------------------------------------------------------


class TestValidateBandsEdgeCases:
    def test_entry_band_min_gt_max_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, ENTRY_BAND_MIN="99", ENTRY_BAND_MAX="80")
        with pytest.raises(ValueError, match="ENTRY_BAND_MIN.*>.*ENTRY_BAND_MAX"):
            cfg.validate_bands()

    def test_min_no_gt_max_no_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, MIN_NO_ENTRY_CENTS="99", MAX_NO_ENTRY_CENTS="85")
        with pytest.raises(ValueError, match="MIN_NO_ENTRY_CENTS.*>.*MAX_NO_ENTRY_CENTS"):
            cfg.validate_bands()

    def test_entry_window_start_ge_end_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch,
                           ENTRY_WINDOW_START_MIN="15.0", ENTRY_WINDOW_END_MIN="12.5")
        with pytest.raises(ValueError, match="Empty entry window"):
            cfg.validate_bands()

    def test_cash_floor_plus_exposure_gt_one_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch,
                           CASH_FLOOR_PCT="0.8", EXPOSURE_CEILING_PCT="0.3")
        with pytest.raises(ValueError, match="CASH_FLOOR_PCT.*EXPOSURE_CEILING_PCT.*> 1.0"):
            cfg.validate_bands()

    def test_gates_atr_hurdle_le_zero_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, GATES_ATR_HURDLE="0")
        with pytest.raises(ValueError, match="GATES_ATR_HURDLE_BTC.*must be > 0"):
            cfg.validate_bands()

    def test_gates_atr_lookback_lt_two_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, GATES_ATR_LOOKBACK="1")
        with pytest.raises(ValueError, match="GATES_ATR_LOOKBACK.*must be >= 2"):
            cfg.validate_bands()

    def test_gates_min_edge_negative_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, GATES_MIN_EDGE="-0.5")
        with pytest.raises(ValueError, match="GATES_MIN_EDGE.*must be >= 0"):
            cfg.validate_bands()

    def test_model_prob_min_outside_range_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, MODEL_PROB_MIN="1.5")
        with pytest.raises(ValueError, match="MODEL_PROB_MIN.*must be in \[0, 1\]"):
            cfg.validate_bands()

    def test_entry_ask_max_outside_range_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, ENTRY_ASK_MAX_CENTS="100")
        with pytest.raises(ValueError, match="ENTRY_ASK_MAX_CENTS.*must be in \[1, 99\]"):
            cfg.validate_bands()

    def test_llm_verdict_ttl_le_zero_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, LLM_VERDICT_TTL_SECONDS="0")
        with pytest.raises(ValueError, match="LLM_VERDICT_TTL_SECONDS.*must be > 0"):
            cfg.validate_bands()

    def test_poly_daily_loss_limit_outside_range_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, POLY_DAILY_LOSS_LIMIT_PCT="1.5")
        with pytest.raises(ValueError, match=r"POLY_DAILY_LOSS_LIMIT_PCT.*must be in \(0, 1\]"):
            cfg.validate_bands()

    def test_kelly_fraction_outside_range_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, KELLY_FRACTION="0")
        with pytest.raises(ValueError, match=r"KELLY_FRACTION.*must be in \(0, 1\]"):
            cfg.validate_bands()

    def test_min_ev_edge_outside_range_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, MIN_EV_EDGE_PCT="-0.1")
        with pytest.raises(ValueError, match="MIN_EV_EDGE_PCT.*must be in \[0, 1\]"):
            cfg.validate_bands()

    def test_max_spread_outside_range_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, MAX_SPREAD_CENTS="100")
        with pytest.raises(ValueError, match=r"MAX_SPREAD_CENTS.*must be in \(0, 100\)"):
            cfg.validate_bands()

    def test_bootstrap_max_fraction_gt_per_trade_pct_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch,
                           PER_TRADE_PCT="0.001", BOOTSTRAP_MAX_FRACTION="0.5")
        with pytest.raises(ValueError, match="BOOTSTRAP_MAX_FRACTION.*must be <="):
            cfg.validate_bands()

    def test_model_min_edge_le_zero_live_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch, DRY_RUN="false", MODEL_MIN_EDGE_CENTS="0")
        with pytest.raises(ValueError, match="MODEL_MIN_EDGE_CENTS.*is <= 0.0"):
            cfg.validate_bands()


# ---------------------------------------------------------------------------
# validate_dry_run edge cases
# ---------------------------------------------------------------------------


class TestValidateDryRunEdgeCases:
    def test_dry_run_false_without_live_explicit_returns_false(
        self, monkeypatch, caplog
    ):
        cfg = _reload_with(monkeypatch, DRY_RUN="false")
        caplog.set_level(logging.ERROR, logger="config")
        assert cfg.validate_dry_run(live_explicit=False) is False
        assert "Refusing to start in live mode" in caplog.text

    def test_live_explicit_without_confirm_live_returns_false(
        self, monkeypatch, caplog
    ):
        cfg = _reload_with(monkeypatch, DRY_RUN="false", KALSHI_CONFIRM_LIVE="false")
        caplog.set_level(logging.ERROR, logger="config")
        assert cfg.validate_dry_run(live_explicit=True) is False
        assert "Refusing to start in live mode" in caplog.text

    def test_live_explicit_with_confirm_live_returns_true(self, monkeypatch):
        cfg = _reload_with(monkeypatch,
                           DRY_RUN="false", KALSHI_CONFIRM_LIVE="true")
        assert cfg.validate_dry_run(live_explicit=True) is True

    def test_dry_run_true_returns_true(self, monkeypatch):
        cfg = _reload_with(monkeypatch, DRY_RUN="true")
        assert cfg.validate_dry_run(live_explicit=False) is True


# ---------------------------------------------------------------------------
# validate_live_risk_floors edge cases
# ---------------------------------------------------------------------------


class _FakePath:
    """Single shared Path stand-in: every attribute access returns self so the
    chain Path(__file__).resolve().parent / "deploy" / "config-fingerprint.references"
    collapses to one object whose read_text() returns configured content."""
    def __init__(self):
        self.content = ""
    def __call__(self, *a, **k):
        return self
    def resolve(self):
        return self
    @property
    def parent(self):
        return self
    def __truediv__(self, other):
        return self
    def read_text(self):
        if getattr(self, "_raise_on_read", False):
            raise OSError("no such file")
        return self.content


class TestValidateLiveRiskFloorsEdgeCases:
    def _set_live_floors(self, monkeypatch, **overrides):
        defaults = {
            "PER_TRADE_PCT": 0.0018,
            "BOOTSTRAP_MAX_FRACTION": 0.0018,
            "MIN_EV_EDGE_PCT": 0.05,
            "GATES_MIN_CUSHION_Z": -0.50,
            "MAX_TRADE_RISK_DOLLARS": 50.0,
        }
        defaults.update(overrides)
        for key, val in defaults.items():
            monkeypatch.setattr(config_module, key, val)
        monkeypatch.setattr(config_module, "DRY_RUN", False)

    def test_missing_reference_file_raises(self, monkeypatch):
        self._set_live_floors(monkeypatch)
        fake = _FakePath()
        fake.content = ""
        fake._raise_on_read = True
        monkeypatch.setattr(config_module, "Path", fake)
        with pytest.raises(ValueError, match="live risk floor reference missing"):
            config_module.validate_live_risk_floors()

    def test_missing_keys_raises(self, monkeypatch):
        self._set_live_floors(monkeypatch, PER_TRADE_PCT=None)
        fake = _FakePath()
        fake.content = "live\tOTHER_KEY\t0.5\n"
        monkeypatch.setattr(config_module, "Path", fake)
        with pytest.raises(ValueError, match="missing key"):
            config_module.validate_live_risk_floors()

    def test_malformed_value_raises(self, monkeypatch):
        self._set_live_floors(monkeypatch)
        fake = _FakePath()
        fake.content = "live\tPER_TRADE_PCT\tnot_a_number\n"
        monkeypatch.setattr(config_module, "Path", fake)
        with pytest.raises(ValueError, match="malformed live reference value"):
            config_module.validate_live_risk_floors()

    def test_per_trade_pct_gt_ref_raises(self, monkeypatch):
        self._set_live_floors(monkeypatch, PER_TRADE_PCT=0.5)
        fake = _FakePath()
        fake.content = ("live\tPER_TRADE_PCT\t0.0018\nlive\tBOOTSTRAP_MAX_FRACTION\t0.0018\n"
                        "live\tMIN_EV_EDGE_PCT\t0.05\nlive\tGATES_MIN_CUSHION_Z\t-0.5\n"
                        "live\tMAX_TRADE_RISK_DOLLARS\t50\n")
        monkeypatch.setattr(config_module, "Path", fake)
        with pytest.raises(ValueError, match="live risk floor violation.*PER_TRADE_PCT"):
            config_module.validate_live_risk_floors()

    def test_min_ev_edge_lt_ref_raises(self, monkeypatch):
        self._set_live_floors(monkeypatch, MIN_EV_EDGE_PCT=0.01)
        fake = _FakePath()
        fake.content = ("live\tPER_TRADE_PCT\t0.0018\nlive\tBOOTSTRAP_MAX_FRACTION\t0.0018\n"
                        "live\tMIN_EV_EDGE_PCT\t0.05\nlive\tGATES_MIN_CUSHION_Z\t-0.5\n"
                        "live\tMAX_TRADE_RISK_DOLLARS\t50\n")
        monkeypatch.setattr(config_module, "Path", fake)
        with pytest.raises(ValueError, match="live risk floor violation.*MIN_EV_EDGE_PCT"):
            config_module.validate_live_risk_floors()

    def test_max_trade_risk_dollars_gt_fifty_raises(self, monkeypatch):
        self._set_live_floors(monkeypatch, MAX_TRADE_RISK_DOLLARS=50.01)
        fake = _FakePath()
        fake.content = ("live\tPER_TRADE_PCT\t0.0018\nlive\tBOOTSTRAP_MAX_FRACTION\t0.0018\n"
                        "live\tMIN_EV_EDGE_PCT\t0.05\nlive\tGATES_MIN_CUSHION_Z\t-0.5\n"
                        "live\tMAX_TRADE_RISK_DOLLARS\t50\n")
        monkeypatch.setattr(config_module, "Path", fake)
        with pytest.raises(ValueError, match="MAX_TRADE_RISK_DOLLARS.*exceeds reference 50.0"):
            config_module.validate_live_risk_floors()

    def test_non_finite_value_raises(self, monkeypatch):
        self._set_live_floors(monkeypatch, PER_TRADE_PCT=float("nan"))
        fake = _FakePath()
        fake.content = ("live\tPER_TRADE_PCT\t0.0018\nlive\tBOOTSTRAP_MAX_FRACTION\t0.0018\n"
                        "live\tMIN_EV_EDGE_PCT\t0.05\nlive\tGATES_MIN_CUSHION_Z\t-0.5\n"
                        "live\tMAX_TRADE_RISK_DOLLARS\t50\n")
        monkeypatch.setattr(config_module, "Path", fake)
        with pytest.raises(ValueError, match="live risk floor non-finite"):
            config_module.validate_live_risk_floors()

    def test_dry_run_returns_early(self, monkeypatch):
        monkeypatch.setattr(config_module, "DRY_RUN", True)
        # Should not raise even with no reference file
        config_module.validate_live_risk_floors()


# ---------------------------------------------------------------------------
# config_hash edge cases
# ---------------------------------------------------------------------------


class TestConfigHashEdgeCases:
    def test_excludes_secret_named_keys(self, monkeypatch):
        before = config_module.config_hash()
        monkeypatch.setattr(config_module, "TEST_HMAC_SECRET", "secret_value",
                            raising=False)
        assert config_module.config_hash() == before

    def test_excludes_log_file_keys(self, monkeypatch):
        before = config_module.config_hash()
        monkeypatch.setattr(config_module, "TEST_APP_LOG_FILE", "/tmp/test.log",
                            raising=False)
        assert config_module.config_hash() == before

    def test_none_value_included_changes_hash(self, monkeypatch):
        # config_hash's condition "value is None or isinstance(...)" INCLUDES
        # None values (appended as NoneType:None), so a None global changes the hash.
        before = config_module.config_hash()
        monkeypatch.setattr(config_module, "TEST_NONE_VALUE", None, raising=False)
        assert config_module.config_hash() != before

    def test_none_value_restores_hash_when_removed(self, monkeypatch):
        # setting then removing a None global restores the hash
        before = config_module.config_hash()
        monkeypatch.setattr(config_module, "TEST_NONE_VALUE", None, raising=False)
        monkeypatch.delattr(config_module, "TEST_NONE_VALUE", raising=False)
        assert config_module.config_hash() == before

    def test_list_value_included(self, monkeypatch):
        before = config_module.config_hash()
        monkeypatch.setattr(config_module, "TEST_LIST_SETTING", [1, 2, 3],
                            raising=False)
        assert config_module.config_hash() != before

    def test_dict_value_included(self, monkeypatch):
        before = config_module.config_hash()
        monkeypatch.setattr(config_module, "TEST_DICT_SETTING", {"a": 1},
                            raising=False)
        assert config_module.config_hash() != before


# ---------------------------------------------------------------------------
# validate_kalshi_base_url edge cases
# ---------------------------------------------------------------------------


class TestValidateKalshiBaseUrlEdgeCases:
    def test_valid_url_passes(self, monkeypatch):
        cfg = _reload_with(monkeypatch,
                           KALSHI_BASE_URL="https://external-api.kalshi.com/trade-api/v2")
        cfg.validate_kalshi_base_url()  # should not raise

    def test_invalid_url_raises(self, monkeypatch):
        cfg = _reload_with(monkeypatch,
                           KALSHI_BASE_URL="https://example.com/api",
                           KALSHI_ALLOW_NONSTANDARD_URL="false")
        with pytest.raises(ValueError, match="must contain '/trade-api/v2'"):
            cfg.validate_kalshi_base_url()

    def test_invalid_url_with_allow_flag_warns(self, monkeypatch, caplog):
        cfg = _reload_with(monkeypatch,
                           KALSHI_BASE_URL="https://example.com/api",
                           KALSHI_ALLOW_NONSTANDARD_URL="true")
        caplog.set_level(logging.WARNING, logger="config")
        cfg.validate_kalshi_base_url()
        assert "does not contain '/trade-api/v2'" in caplog.text


# ---------------------------------------------------------------------------
# defaults
# ---------------------------------------------------------------------------


class TestConfigDefaults:
    def test_log_level_default(self, monkeypatch):
        monkeypatch.delenv("LOG_LEVEL", raising=False)
        importlib.reload(config_module)
        assert config_module.LOG_LEVEL == "INFO"

    def test_n8n_base_url_default(self, monkeypatch):
        monkeypatch.delenv("N8N_BASE_URL", raising=False)
        importlib.reload(config_module)
        assert config_module.N8N_BASE_URL == "http://127.0.0.1:5678"
