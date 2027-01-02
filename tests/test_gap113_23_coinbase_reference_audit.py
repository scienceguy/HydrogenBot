"""
GAP113-23 audit tests: coinbase_reference.py credential/guard edge coverage.

Scope: edges the existing coinbase suites leave open. The suites touching the
module (test_coinbase_reference.py, test_gap46_05, test_gap63_14,
test_gap103_05, test_live_only_guard_divergence, test_gap106_14) were
inventoried; the edges below are not covered by their test names or greps.

Pinned NEW edges:
  * _read_mirror_value: invalid JSON, directory, null value, and the
    0o600/0o640/0o604 permission boundary.
  * _read_credential_file: empty/whitespace "value", malformed JSON message,
    extra keys, raw non-JSON text.
  * _load_credential: knob > env > mirror precedence; whitespace-only knob/env
    falls through to the next source.
  * _load_signer: wrong decoded lengths (16/31/33/63/65), 64-byte seed+public,
    unpadded base64, non-Ed25519 PEM (EC).
  * bearer_token: real Ed25519 signature verification and tamper detection,
    plus the nbf/exp window around now.
  * check_divergence: reason precedence (both missing, stale ref + missing
    fast, missing fast + stale fast), negative max_bps, max_age_seconds=0
    boundary.
  * guard_pair: custom max_bps/max_age overrides, both-missing precedence.
  * anchor_stats: exact key set and a fresh mutable copy per call.
  * module env knobs are read at import (subprocess).

Pure/mocked fixtures only: tmp_path files, generated keys, monkeypatched feeds.
No network, no credentials, no services. ASCII-only.

Known module gaps are NOT asserted here: G1 (zero-reference ZeroDivisionError)
and G2 (zero-tick anchor serving 0.0) are already recorded by
test_gap46_05 and remain failing by design; this file adds only defined
behaviour.
"""

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

import coinbase_reference as cr
import config


def _write_json(path, value, mode=0o600):
    path.write_text(json.dumps(value))
    os.chmod(path, mode)
    return path


def _write_raw(path, text, mode=0o600):
    path.write_text(text)
    os.chmod(path, mode)
    return path


def _ed25519():
    key = ed25519.Ed25519PrivateKey.generate()
    seed = key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    pub = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return key, seed, pub


def _pub(key):
    return key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _unb64(segment):
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


# -- _read_mirror_value ------------------------------------------------------


def test_read_mirror_value_invalid_json_returns_empty(tmp_path):
    bad = _write_raw(tmp_path / "bad.json", "{not json")
    assert cr._read_mirror_value(bad) == ""


def test_read_mirror_value_directory_returns_empty(tmp_path):
    d = tmp_path / "mirror_dir"
    d.mkdir()
    os.chmod(d, 0o700)  # no group/other bits, so the mode check passes and
    # the read fails with IsADirectoryError, which the helper swallows
    assert cr._read_mirror_value(d) == ""


def test_read_mirror_value_null_value_returns_empty(tmp_path):
    m = _write_json(tmp_path / "null.json", {"value": None})
    assert cr._read_mirror_value(m) == ""


def test_read_mirror_value_permission_boundary(tmp_path):
    ok = _write_json(tmp_path / "ok.json", {"value": "k"}, 0o600)
    group = _write_json(tmp_path / "group.json", {"value": "k"}, 0o640)
    other = _write_json(tmp_path / "other.json", {"value": "k"}, 0o604)
    assert cr._read_mirror_value(ok) == "k"
    assert cr._read_mirror_value(group) == ""
    assert cr._read_mirror_value(other) == ""


# -- _read_credential_file ---------------------------------------------------


def test_read_credential_file_empty_and_whitespace_value_rejected(tmp_path):
    for value in ("", "   "):
        p = _write_json(tmp_path / f"value_{len(value)}.json",
                        {"value": value})
        with pytest.raises(cr.CoinbaseConfigError,
                           match="empty 'value' field"):
            cr._read_credential_file(p, "API key name")


def test_read_credential_file_malformed_json_message(tmp_path):
    bad = _write_raw(tmp_path / "bad.json", "{not json")
    with pytest.raises(cr.CoinbaseConfigError, match="not valid JSON"):
        cr._read_credential_file(bad, "private key")


def test_read_credential_file_extra_keys_ignored(tmp_path):
    p = _write_json(tmp_path / "extra.json",
                    {"value": "key-name", "extra": 1})
    assert cr._read_credential_file(p, "API key name") == "key-name"


def test_read_credential_file_raw_non_json_text_returned(tmp_path):
    p = _write_raw(tmp_path / "raw.txt", "  raw-key-value\n")
    assert cr._read_credential_file(p, "API key name") == "raw-key-value"


# -- _load_credential precedence --------------------------------------------


def test_load_credential_precedence_knob_beats_env_and_mirror(tmp_path,
                                                             monkeypatch):
    knob = _write_json(tmp_path / "knob.json", {"value": "knob-value"})
    bw = _write_json(tmp_path / "bw.json", {"value": "bw-value"})
    monkeypatch.setenv("GAP113_23_ENV", "env-value")
    assert cr._load_credential(str(knob), "GAP113_23_ENV", bw,
                              "API key name") == "knob-value"


def test_load_credential_precedence_env_beats_mirror(tmp_path, monkeypatch):
    bw = _write_json(tmp_path / "bw.json", {"value": "bw-value"})
    monkeypatch.setenv("GAP113_23_ENV", "env-value")
    assert cr._load_credential("", "GAP113_23_ENV", bw,
                              "API key name") == "env-value"


def test_load_credential_whitespace_knob_or_env_falls_through(tmp_path,
                                                              monkeypatch):
    bw = _write_json(tmp_path / "bw.json", {"value": "bw-value"})
    monkeypatch.setenv("GAP113_23_ENV", "env-value")
    # whitespace-only knob is stripped to empty and falls through to env
    assert cr._load_credential("   ", "GAP113_23_ENV", bw,
                              "API key name") == "env-value"
    # whitespace-only env value is stripped to empty and falls through to BW
    monkeypatch.setenv("GAP113_23_ENV", "   ")
    assert cr._load_credential("", "GAP113_23_ENV", bw,
                              "API key name") == "bw-value"


# -- _load_signer -----------------------------------------------------------


@pytest.mark.parametrize("n", [16, 31, 33, 63, 65])
def test_load_signer_rejects_wrong_decoded_lengths(n):
    value = base64.b64encode(b"\x00" * n).decode()
    with pytest.raises(cr.CoinbaseConfigError, match=f"decodes to {n} bytes"):
        cr._load_signer(value)


def test_load_signer_accepts_64_byte_seed_plus_public():
    key, seed, pub = _ed25519()
    signer64 = cr._load_signer(base64.b64encode(seed + pub).decode())
    signer32 = cr._load_signer(base64.b64encode(seed).decode())
    assert _pub(signer64) == _pub(signer32) == _pub(key)


def test_load_signer_accepts_unpadded_base64():
    key, seed, _ = _ed25519()
    value = base64.b64encode(seed).decode().rstrip("=")
    signer = cr._load_signer(value)
    assert _pub(signer) == _pub(key)


def test_load_signer_rejects_non_ed25519_pem():
    ec_key = ec.generate_private_key(ec.SECP256R1())
    pem = ec_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    with pytest.raises(cr.CoinbaseConfigError, match="not Ed25519"):
        cr._load_signer(pem)


# -- bearer_token: real signature verification --------------------------------


def test_bearer_token_signature_verifies_and_tamper_detected():
    key, _, _ = _ed25519()
    creds = cr.CoinbaseCredentials(key_name="test-key-name", _signer=key)
    token = creds.bearer_token(
        "POST", "/api/v3/brokerage/orders", host="api.example.test")
    header_seg, payload_seg, sig_seg = token.split(".")
    header = json.loads(_unb64(header_seg))
    claims = json.loads(_unb64(payload_seg))
    assert header["kid"] == "test-key-name"
    assert claims["uri"] == "POST api.example.test/api/v3/brokerage/orders"
    assert claims["aud"] == ["brokerage"]
    assert claims["sub"] == "test-key-name"
    # GAP63-14 already records the alg/iss divergences (header ES256 vs the
    # Ed25519 signer; iss "coinbase-cloud" vs documented "cdp"), so this
    # test pins only the cryptographic property: the signature verifies and
    # a tampered payload does not.
    assert claims["exp"] - claims["nbf"] == 120
    now = int(time.time())
    assert claims["nbf"] <= now < claims["exp"]
    signing_input = f"{header_seg}.{payload_seg}".encode()
    key.public_key().verify(_unb64(sig_seg), signing_input)
    # Re-encode a tampered payload with the original signature: verification
    # must fail, which is the actual anti-tamper property.
    tampered = _unb64(payload_seg) + b" "
    tampered_seg = base64.urlsafe_b64encode(tampered).rstrip(b"=").decode()
    with pytest.raises(InvalidSignature):
        key.public_key().verify(
            _unb64(sig_seg), f"{header_seg}.{tampered_seg}".encode())


# -- check_divergence precedence / edge thresholds ---------------------------


def test_check_divergence_reason_precedence():
    both_missing = cr.check_divergence(None, None)
    assert both_missing.blocked and both_missing.reason == "reference_missing"
    stale_ref_missing_fast = cr.check_divergence(
        None, 100.0, reference_age_seconds=99.0, fast_age_seconds=0.1)
    assert stale_ref_missing_fast.reason == "reference_stale"
    missing_fast_stale_fast = cr.check_divergence(
        None, 100.0, fast_age_seconds=99.0)
    assert missing_fast_stale_fast.reason == "fast_missing"


def test_check_divergence_negative_max_bps_blocks():
    d = cr.check_divergence(100.0, 100.0, max_bps=-1.0)
    assert d.blocked and d.reason == "divergence_exceeds_threshold"


def test_check_divergence_zero_max_age_boundary():
    equal = cr.check_divergence(
        100.0, 100.0, fast_age_seconds=0.0, reference_age_seconds=0.0,
        max_age_seconds=0.0)
    assert equal.blocked is False and equal.reason == "within_threshold"
    stale = cr.check_divergence(
        100.0, 100.0, fast_age_seconds=0.001, reference_age_seconds=0.0,
        max_age_seconds=0.0)
    assert stale.blocked and stale.reason == "fast_stale"


# -- guard_pair overrides / both-missing precedence ---------------------------


def test_guard_pair_custom_bounds_and_both_missing_precedence():
    with patch.object(cr, "read_pair",
                      return_value=(102.0, 0.1, 100.0, 0.1)):
        relaxed = cr.guard_pair("BTC", max_bps=1000.0, max_age_seconds=10.0)
        assert relaxed.blocked is False and relaxed.reason == "within_threshold"
        strict = cr.guard_pair("BTC")
        assert strict.blocked and strict.reason == "divergence_exceeds_threshold"
    with patch.object(cr, "read_pair", return_value=(None, None, None, None)):
        both_missing = cr.guard_pair("BTC")
        assert both_missing.reason == "reference_missing"


# -- anchor_stats: exact keys and a fresh copy --------------------------------


def test_anchor_stats_exact_keys_and_fresh_copy():
    stats = cr.anchor_stats()
    assert set(stats) == {"stale", "future_skew", "out_of_order"}
    stats["stale"]["BTC"] = 999999
    stats["future_skew"]["ETH"] = 999999
    stats["out_of_order"]["DOGE"] = 999999
    again = cr.anchor_stats()
    assert again["stale"].get("BTC", 0) != 999999
    assert again["future_skew"].get("ETH", 0) != 999999
    assert again["out_of_order"].get("DOGE", 0) != 999999


# -- module env knobs are read at import --------------------------------------


def test_module_env_knobs_read_at_import():
    repo_root = Path(cr.__file__).resolve().parent
    code = (
        "import json, coinbase_reference as cr;"
        "print(json.dumps([cr.DIVERGENCE_MAX_BPS,"
        " cr.REFERENCE_MAX_AGE_SECONDS, cr.COINBASE_API_BASE_URL]))"
    )
    env = os.environ.copy()
    env.update({
        "REFERENCE_DIVERGENCE_MAX_BPS": "25",
        "REFERENCE_MAX_AGE_SECONDS": "2.5",
        "COINBASE_API_BASE_URL": "https://example.test",
    })
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=str(repo_root), env=env,
        capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [25.0, 2.5, "https://example.test"]


# -- load_credentials end-to-end precedence -----------------------------------


def test_load_credentials_knob_beats_env_end_to_end(tmp_path, monkeypatch):
    key, seed, pub = _ed25519()
    _, env_seed, _ = _ed25519()
    knob_key = _write_json(tmp_path / "knob_key.json",
                          {"value": "knob-key-name"})
    knob_priv = _write_json(
        tmp_path / "knob_priv.json",
        {"value": base64.b64encode(seed).decode()})
    monkeypatch.setattr(config, "COINBASE_API_KEY_FILE", str(knob_key))
    monkeypatch.setattr(config, "COINBASE_PRIVATE_KEY_FILE", str(knob_priv))
    monkeypatch.setenv("COINBASE_API_KEY_FILE", "env-key-name")
    monkeypatch.setenv("COINBASE_PRIVATE_KEY_FILE",
                      base64.b64encode(env_seed).decode())
    monkeypatch.setattr(cr, "_BW_API_KEY_FILE", tmp_path / "bw_key.json")
    monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", tmp_path / "bw_priv.json")
    creds = cr.load_credentials()
    assert creds.key_name == "knob-key-name"
    assert _pub(creds._signer) == pub


def test_load_credentials_env_beats_bw_end_to_end(tmp_path, monkeypatch):
    _, env_seed, env_pub = _ed25519()
    _, bw_seed, _ = _ed25519()
    bw_key = _write_json(tmp_path / "bw_key.json", {"value": "bw-key-name"})
    bw_priv = _write_json(
        tmp_path / "bw_priv.json",
        {"value": base64.b64encode(bw_seed).decode()})
    monkeypatch.setattr(config, "COINBASE_API_KEY_FILE", "")
    monkeypatch.setattr(config, "COINBASE_PRIVATE_KEY_FILE", "")
    monkeypatch.setenv("COINBASE_API_KEY_FILE", "env-key-name")
    monkeypatch.setenv("COINBASE_PRIVATE_KEY_FILE",
                      base64.b64encode(env_seed).decode())
    monkeypatch.setattr(cr, "_BW_API_KEY_FILE", bw_key)
    monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", bw_priv)
    creds = cr.load_credentials()
    assert creds.key_name == "env-key-name"
    assert _pub(creds._signer) == env_pub