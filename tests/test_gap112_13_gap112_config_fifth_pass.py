#!/usr/bin/env python3
"""GAP112-13: DRY-only FIFTH-pass edge audit of config.py.

EXISTING COVERAGE (not duplicated here):
  tests/test_config.py: _env_bool recognized/1/yes/on/0/no/off and unrecognized
    -> default with warning (reload-based); _env_str empty/actual; validate_pnl_
    reconcile (interval 0); _default_allow_no_buys 7 combos (no_only x dry_run x
    ""/"false"/"true"); log rotation; exit-take-profit warnings; band defaults.
  tests/test_gap110_22 (fourth pass): _env_float/_env_int/_env_str invalid/empty/
    negative/huge/nan/inf/whitespace/float-string; _env_bool inline comment,
    case, off variant; all validate_bands invariants; validate_credentials
    missing/malformed; validate_dry_run returns; config_hash exclusions and
    None/list/dict inclusion; URL checks; log level; n8n default.
  tests/test_gap103_15: live risk floors ULP boundaries, nan/inf non-finite,
    reference parsing/strip/missing/directory; validate_credentials whitespace
    key id [xfail] and empty key file [xfail].
  tests/test_gap112_15 (fifth pass, other lane): validate_pnl_reconcile - not
    duplicated here.
  tests/test_gap64_01: validate_config_parity and credentials basics.

GAPS THIS FILE FILLS (the edges those suites leave open):
  1. _env_bool extended vocabulary: y/t/n/f/enabled/disabled (test_config only
     covers true/1/yes/on/false/0/no/off), padded " TRUE ", inline comment
     "true#x"/"false # c", and comment-only/"   " -> default.
  2. _default_allow_no_buys accepted configured values beyond the 7 existing
     asserts: "1"/"yes"/" on "/"TRUE" -> True.
  3. _default_allow_no_buys silent clamp: "2"/"maybe"/"y"/"enabled"/"t"/""
     -> False with NO warning (the function never logs; _env_bool's vocabulary
     and this function's differ - y/enabled/t are booleans here but not for
     allow-no-buys).
  4. _default_allow_no_buys non-str configured (None/False/True): falsy ->
     not no_only, True -> str(True)="true" -> True.
  5. _default_allow_no_buys dry_run is not consulted: identical results for
     dry_run True/False (documents the unused parameter).
  6. _env_str non-str default leak: with the env unset and default None/0/False,
     the function returns that non-str default unchanged, violating its string
     contract [xfail tripwire].
  7. _env_int accepts signs/underscores/leading zeros ("+5","05","1_000","-0",
     "007") while _env_int("1e3") raises ValueError where float parses 1000.0
     (notation asymmetry: no exponent support in int).
  8. _resolve_secret_key: env wins over the bw file; bw JSON value is stripped;
     invalid JSON / missing "value" / non-str value / missing file all return ""
     instead of raising.
  9. config_hash with non-finite values: nan/inf hashes are stable across calls
     and distinct from each other (no crash, no ordering dependence).
 10. config_hash type sensitivity: a probe key set to 1 / True / 1.0 yields
     three distinct hashes, and removing the key restores the base hash exactly.
 11. validate_credentials extension of the gap64 xfail family: whitespace-only
     KALSHI_PRIVATE_KEY_CONTENT ("   ") is truthy so it is accepted as a key
     source [xfail tripwire]; an existing DIRECTORY as KALSHI_KEY_FILE passes
     the exists() check [xfail tripwire].
 12. validate_kalshi_base_url substring over-match: a URL that contains
     "/trade-api/v2" only in a query string passes validation [xfail tripwire;
     the check is a raw substring test, not a path check].
 13. _env_* helpers called with a Path as the env NAME raise TypeError from
     os.environ.get instead of a ValueError/default [xfail tripwire].

PINNED OBSERVATIONS (docstring only): _default_allow_no_buys takes dry_run but
never reads it; its accepted configured set is exactly
{"1","true","yes","on"} (case-insensitive, stripped), unlike _env_bool which
also accepts y/t/n/f/enabled/disabled; non-finite handling for live floors is
covered by test_gap103_15 (not duplicated) and _env_float nan/inf parsing by
test_gap110_22 (not duplicated). Scope: production read-only (config.py
imported, never edited); pure/mocked fixtures (tmp_path homes, monkeypatched
globals/env), no live network/keys/services, DRY only, ASCII only.
"""
from __future__ import annotations

import json
import pathlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config as config_module  # noqa: E402


# --- 1-2: _env_bool extended vocabulary and comment-only fallback ----------


@pytest.mark.parametrize("raw,expected", [
    ("y", True), ("t", True), ("n", False), ("f", False),
    ("enabled", True), ("disabled", False),
    (" TRUE ", True), (" false # c", False),
    ("true#x", True), ("false#x", False),
])
def test_env_bool_extended_vocabulary(monkeypatch, raw, expected):
    """Extended vocab plus padded/inline-comment forms (test_config covers only
    the 8 basic words)."""
    monkeypatch.setenv("BETA_BOOL_PROBE", raw)
    assert config_module._env_bool("BETA_BOOL_PROBE", "DEF") is expected


@pytest.mark.parametrize("raw", ["#only", "   ", "\t\n"])
def test_env_bool_comment_only_and_blank_default(monkeypatch, raw):
    """Comment-only/blank values fall back to the default without raising."""
    monkeypatch.setenv("BETA_BOOL_BLANK", raw)
    assert config_module._env_bool("BETA_BOOL_BLANK", "DEF") == "DEF"


# --- 3-6: _default_allow_no_buys extension and dry_run non-use ------------


@pytest.mark.parametrize("configured", ["1", "true", "TRUE", " yes ", " on "])
def test_default_allow_no_buys_accepted_configured_values(configured):
    """The full accepted set for an explicit configured value (test_config has
    only ""/"false"/"true")."""
    assert config_module._default_allow_no_buys(True, False, configured) is True


@pytest.mark.parametrize("configured", ["2", "maybe", "y", "enabled", "t", ""])
def test_default_allow_no_buys_unrecognized_configured_is_false_silently(
        configured):
    """Silent clamp: unrecognized configured values mean False and the function
    never warns (unlike _env_bool)."""
    assert config_module._default_allow_no_buys(True, False, configured) is False


@pytest.mark.parametrize("configured,expected", [
    (None, False), (False, False), (True, True),
])
def test_default_allow_no_buys_non_str_configured(configured, expected):
    """Non-str configured (callers pass None/bool from money_approval): falsy ->
    not no_only, True -> 'true' -> True."""
    no_only = not expected
    assert (config_module._default_allow_no_buys(no_only, False, configured)
            is expected)


def test_default_allow_no_buys_dry_run_does_not_change_result():
    """The dry_run parameter is not consulted: same result for True/False."""
    for no_only in (True, False):
        for configured in ("", "false", "true", "2"):
            assert (config_module._default_allow_no_buys(no_only, True, configured)
                    == config_module._default_allow_no_buys(no_only, False,
                                                            configured))


@pytest.mark.parametrize("default", [None, 0, False])
@pytest.mark.xfail(strict=False, reason="env unset with a non-str default returns it unchanged; desired contract is str")
def test_env_str_non_str_default_returned_unchanged(monkeypatch, default):
    """_env_str returns a non-str default unchanged when the env is unset,
    violating its string contract [xfail tripwire]."""
    monkeypatch.delenv("BETA_STR_PROBE", raising=False)
    got = config_module._env_str("BETA_STR_PROBE", default)
    assert isinstance(got, str)


# --- 7-9: numeric notation asymmetry and config_hash non-finite/type -----


@pytest.mark.parametrize("raw,expected", [
    ("+5", 5), ("05", 5), ("1_000", 1000), ("-0", 0), ("007", 7),
])
def test_env_int_signs_underscores_leading_zeros(monkeypatch, raw, expected):
    """int() accepts signs, underscores and leading zeros (no fourth-pass item)."""
    monkeypatch.setenv("BETA_INT_PROBE", raw)
    assert config_module._env_int("BETA_INT_PROBE", -1) == expected


def test_env_int_exponent_raises_while_float_parses(monkeypatch):
    """Notation asymmetry: int('1e3') raises ValueError, float('1e3') is 1000.0."""
    monkeypatch.setenv("BETA_INT_EXP", "1e3")
    with pytest.raises(ValueError):
        config_module._env_int("BETA_INT_EXP", -1)
    monkeypatch.setenv("BETA_FLOAT_EXP", "1e3")
    assert config_module._env_float("BETA_FLOAT_EXP", -1) == 1000.0


def test_config_hash_non_finite_values_stable_and_distinct(monkeypatch):
    """Non-finite globals hash stably across calls and differ from each other."""
    monkeypatch.setattr(config_module, "BETA_HASH_NAN", float("nan"),
                        raising=False)
    monkeypatch.setattr(config_module, "BETA_HASH_INF", float("inf"),
                        raising=False)
    h1 = config_module.config_hash()
    h2 = config_module.config_hash()
    assert h1 == h2
    # swap in the other non-finite value and re-hash
    monkeypatch.setattr(config_module, "BETA_HASH_NAN", float("inf"),
                        raising=False)
    h_inf = config_module.config_hash()
    assert h_inf != h1


def test_config_hash_type_sensitive_and_restores(monkeypatch):
    """1 / True / 1.0 hash distinctly; removing the probe restores the base."""
    h_base = config_module.config_hash()
    monkeypatch.setattr(config_module, "BETA_HASH_PROBE", 1, raising=False)
    h_one = config_module.config_hash()
    monkeypatch.setattr(config_module, "BETA_HASH_PROBE", True, raising=False)
    h_true = config_module.config_hash()
    monkeypatch.setattr(config_module, "BETA_HASH_PROBE", 1.0, raising=False)
    h_float = config_module.config_hash()
    assert len({h_one, h_true, h_float}) == 3
    monkeypatch.delattr(config_module, "BETA_HASH_PROBE", raising=False)
    assert config_module.config_hash() == h_base


# --- 10-11: _resolve_secret_key with a tmp home -----------------------------


def _make_bw(tmp_path, name, payload):
    d = tmp_path / ".secrets" / "bw"
    d.mkdir(parents=True, exist_ok=True)
    # _resolve_secret_key looks up <lower name>.json, so the file name is
    # lowercased to match the lookup key (test-side fix after the first run).
    (d / f"{name.lower()}.json").write_text(payload)
    return d


def test_resolve_secret_key_env_wins_and_bw_value_stripped(monkeypatch, tmp_path):
    """bw JSON value is stripped; an env value wins over the file."""
    _make_bw(tmp_path, "beta_resolve_probe", json.dumps({"value": "  bwval  "}))
    monkeypatch.setattr(pathlib.Path, "home",
                        staticmethod(lambda: tmp_path))
    monkeypatch.delenv("BETA_RESOLVE_PROBE", raising=False)
    assert config_module._resolve_secret_key("BETA_RESOLVE_PROBE") == "bwval"
    monkeypatch.setenv("BETA_RESOLVE_PROBE", "envval")
    assert config_module._resolve_secret_key("BETA_RESOLVE_PROBE") == "envval"


def test_resolve_secret_key_invalid_or_missing_value_returns_empty(
        monkeypatch, tmp_path):
    """Invalid JSON, missing 'value', non-str value and missing file all give ""
    instead of raising."""
    _make_bw(tmp_path, "beta_bad_json", "{not json")
    _make_bw(tmp_path, "beta_emptyval", "{}")
    _make_bw(tmp_path, "beta_nonstr", json.dumps({"value": 123}))
    monkeypatch.setattr(pathlib.Path, "home",
                        staticmethod(lambda: tmp_path))
    monkeypatch.delenv("BETA_BAD_JSON", raising=False)
    monkeypatch.delenv("BETA_EMPTYVAL", raising=False)
    monkeypatch.delenv("BETA_NONSTR", raising=False)
    assert config_module._resolve_secret_key("BETA_BAD_JSON") == ""
    assert config_module._resolve_secret_key("BETA_EMPTYVAL") == ""
    assert config_module._resolve_secret_key("BETA_NONSTR") == ""
    assert config_module._resolve_secret_key("BETA_MISSING") == ""


# --- 12-13: validate_credentials extensions (gap64 xfail family) ------------


@pytest.mark.xfail(strict=False, reason="whitespace-only key content is truthy so it passes as a key source")
def test_validate_credentials_whitespace_private_key_content_accepted(
        monkeypatch):
    """Whitespace-only KALSHI_PRIVATE_KEY_CONTENT is truthy so it is accepted as
    a key source [xfail tripwire extending gap64's empty-key-file xfail]."""
    monkeypatch.setattr(config_module, "KALSHI_KEY_ID", "kid")
    monkeypatch.setattr(config_module, "KALSHI_PRIVATE_KEY_CONTENT", "   ")
    monkeypatch.setattr(config_module, "KALSHI_KEY_FILE", "")
    with pytest.raises(ValueError):
        config_module.validate_credentials()


@pytest.mark.xfail(strict=False, reason="exists() accepts a directory; the path is not opened as a file")
def test_validate_credentials_directory_as_key_file_accepted(
        monkeypatch, tmp_path):
    """An existing directory as KALSHI_KEY_FILE passes the exists() check
    [xfail tripwire]."""
    monkeypatch.setattr(config_module, "KALSHI_KEY_ID", "kid")
    monkeypatch.setattr(config_module, "KALSHI_PRIVATE_KEY_CONTENT", "")
    monkeypatch.setattr(config_module, "KALSHI_KEY_FILE", str(tmp_path))
    with pytest.raises(ValueError):
        config_module.validate_credentials()


# --- 14: validate_kalshi_base_url substring over-match ----------------------


@pytest.mark.xfail(strict=False, reason="the URL check is a raw substring test, not a path check")
def test_validate_kalshi_base_url_query_only_substring_passes(monkeypatch):
    """A URL containing '/trade-api/v2' only in a query string passes; the check
    is a raw substring test [xfail tripwire]."""
    monkeypatch.setattr(config_module, "KALSHI_BASE_URL",
                        "https://evil.example/?next=/trade-api/v2")
    monkeypatch.setattr(config_module, "KALSHI_ALLOW_NONSTANDARD_URL", False)
    with pytest.raises(ValueError):
        config_module.validate_kalshi_base_url()


# --- 15: str/Path type crashes on the helper names ---------------------------


@pytest.mark.xfail(strict=False, reason="os.environ.get raises TypeError for a Path name instead of ValueError/default")
def test_env_helpers_path_name_type_crash():
    """Passing a Path as the env NAME raises TypeError from os.environ.get in
    all four helpers; a graceful ValueError/default is the desired contract
    [xfail tripwire]."""
    for fn in (config_module._env_float, config_module._env_int,
               config_module._env_bool, config_module._env_str):
        try:
            got = fn(pathlib.Path("BETA_PATH_NAME"), "DEF")
        except ValueError:
            continue  # graceful error
        assert got == "DEF"