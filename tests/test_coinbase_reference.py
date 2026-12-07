"""Tests for coinbase_reference.py - Coinbase reference anchor + anti-spoof guard.

Offline by construction: no network, no real credentials. Fakes/monkeypatch
only. The credential shapes used here are copies of what the Bitwarden mirror
actually holds (name/n8n_name/source/value; base64 64-byte Ed25519 blob), and
the values are fake - no real key material in this file.
"""
import base64
import json
import logging

import pytest

import config
import coinbase_reference
from coinbase_reference import (CoinbaseConfigError, Divergence,
                                check_divergence, load_credentials)
from redstone_feed import TickValidator

# A fake Ed25519 seed, base64'd like the mirror's private-key value.
_FAKE_SEED = base64.b64encode(bytes(range(32)) + bytes(range(32))).decode()
_FAKE_KEY_NAME = "organizations/00000000-0000-0000-0000-000000000000/apiKeys/11111111-1111-1111-1111-111111111111"

_CRED_ENV = ("COINBASE_API_KEY_FILE", "COINBASE_PRIVATE_KEY_FILE")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """No ambient Coinbase config and no BW mirror can leak into a test."""
    for name in _CRED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "COINBASE_API_KEY_FILE", "/nonexistent/key.json")
    monkeypatch.setattr(config, "COINBASE_PRIVATE_KEY_FILE", "/nonexistent/priv.json")
    monkeypatch.setattr(coinbase_reference, "_BW_API_KEY_FILE",
                        coinbase_reference.Path("/nonexistent/key.json"))
    monkeypatch.setattr(coinbase_reference, "_BW_PRIVATE_KEY_FILE",
                        coinbase_reference.Path("/nonexistent/priv.json"))


def _mirror(tmp_path, key_name=_FAKE_KEY_NAME, private=_FAKE_SEED):
    import os
    api = tmp_path / "coinbase_api_key.json"
    api.write_text(json.dumps({"name": "cb", "value": key_name}))
    priv = tmp_path / "coinbase_private_key.json"
    priv.write_text(json.dumps({"name": "cb", "value": private}))
    os.chmod(api, 0o600)  # the loader refuses group/other-readable credentials
    os.chmod(priv, 0o600)
    return api, priv


class _Clock:
    def __init__(self, now_ms=1_700_000_000_000):
        self.now = now_ms

    def __call__(self):
        return self.now

    def advance(self, delta_ms):
        self.now += delta_ms


# -- Credential-by-reference loader --------------------------------------------


def test_missing_credential_file_error_names_the_file(tmp_path):
    missing = tmp_path / "absent.json"
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "COINBASE_API_KEY_FILE", str(missing))
    try:
        with pytest.raises(CoinbaseConfigError) as exc:
            load_credentials()
        assert str(missing) in str(exc.value)
    finally:
        monkey.undo()


def test_missing_credentials_name_the_var_and_the_mirror(monkeypatch):
    """With no knob, no env and no mirror the ONE error names all three."""
    monkeypatch.setattr(config, "COINBASE_API_KEY_FILE", "")
    monkeypatch.setattr(config, "COINBASE_PRIVATE_KEY_FILE", "")
    with pytest.raises(CoinbaseConfigError) as exc:
        load_credentials()
    msg = str(exc.value)
    assert "COINBASE_API_KEY_FILE" in msg
    assert "mirror" in msg and ".json" in msg


def test_insecure_permissions_are_refused_without_leaking_the_value(tmp_path):
    api, priv = _mirror(tmp_path)
    import os
    os.chmod(api, 0o644)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "COINBASE_API_KEY_FILE", str(api))
    monkey.setattr(config, "COINBASE_PRIVATE_KEY_FILE", str(priv))
    try:
        with pytest.raises(CoinbaseConfigError) as exc:
            load_credentials()
        assert "insecure" in str(exc.value)
        assert _FAKE_KEY_NAME not in str(exc.value)
    finally:
        monkey.undo()


def test_credential_value_never_reaches_a_log_or_an_exception(tmp_path, caplog):
    api, priv = _mirror(tmp_path)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "COINBASE_API_KEY_FILE", str(api))
    monkey.setattr(config, "COINBASE_PRIVATE_KEY_FILE", str(priv))
    try:
        with caplog.at_level(logging.DEBUG):
            creds = load_credentials()
            token = creds.bearer_token("GET", "/api/v3/brokerage/accounts")
        # The private key never appears in a log record or the repr.
        assert _FAKE_SEED not in "".join(r.getMessage() for r in caplog.records)
        assert _FAKE_SEED not in repr(creds)
        assert _FAKE_SEED not in token
        assert "***REDACTED***" in repr(creds)
    finally:
        monkey.undo()


def test_bad_private_key_shape_error_names_no_value(tmp_path):
    api, _ = _mirror(tmp_path, private="not-base64-and-not-a-pem")
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "COINBASE_API_KEY_FILE", str(api))
    monkey.setattr(config, "COINBASE_PRIVATE_KEY_FILE",
                   str(tmp_path / "coinbase_private_key.json"))
    try:
        with pytest.raises(CoinbaseConfigError) as exc:
            load_credentials()
        assert "not-base64-and-not-a-pem" not in str(exc.value)
    finally:
        monkey.undo()


def test_resolved_token_is_a_three_segment_jwt_bound_to_the_uri(tmp_path):
    api, priv = _mirror(tmp_path)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "COINBASE_API_KEY_FILE", str(api))
    monkey.setattr(config, "COINBASE_PRIVATE_KEY_FILE", str(priv))
    try:
        creds = load_credentials()
        token = creds.bearer_token("GET", "/api/v3/brokerage/accounts")
    finally:
        monkey.undo()
    header, payload, sig = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))["alg"] == "ES256"
    assert claims["uri"].endswith("/api/v3/brokerage/accounts")
    assert claims["aud"] == ["brokerage"]
    assert claims["exp"] - claims["nbf"] == 120
    assert sig


# -- The startup gate's Coinbase degradation path ------------------------------


def test_startup_gate_degrades_to_the_coinbase_anchor(monkeypatch, caplog):
    from redstone_feed import startup_gate
    with caplog.at_level(logging.WARNING):
        plan = startup_gate(require_auth=True, fail_fast=False, env={})
    assert plan.degraded
    assert plan.fallback_anchor == "coinbase"
    reason = plan.degrade_reason
    for token in ("COINBASE", "DNS", "TLS", "KEY"):
        assert token in reason
    assert any("COINBASE" in r.getMessage() for r in caplog.records)


def test_startup_gate_fail_fast_names_the_coinbase_fallback(monkeypatch):
    from redstone_feed import RedstoneConfigError, startup_gate
    with pytest.raises(RedstoneConfigError) as exc:
        startup_gate(require_auth=True, fail_fast=True, env={})
    assert "coinbase_reference.anchor_price" in str(exc.value)


# -- Anti-spoof divergence guard -----------------------------------------------


def test_divergence_within_threshold_is_not_blocked():
    verdict = check_divergence(100.00, 100.05)
    assert verdict.blocked is False
    assert verdict.reason == "within_threshold"
    assert verdict.bps == pytest.approx(5.0, abs=0.01)


def test_divergence_outside_the_15bps_threshold_blocks():
    verdict = check_divergence(100.00, 100.20)
    assert verdict.blocked is True
    assert verdict.reason == "divergence_exceeds_threshold"
    assert verdict.bps == pytest.approx(20.0, rel=0.01)


def test_divergence_boundary_is_not_blocked():
    # Exactly 15bps must pass: the guard blocks strictly over the threshold.
    verdict = check_divergence(100.00, 100.15)
    assert verdict.blocked is False
    assert verdict.bps == pytest.approx(15.0, rel=0.01)


def test_stale_reference_tick_blocks_rather_than_passes():
    verdict = check_divergence(100.00, 100.00, None, 1.5)
    assert isinstance(verdict, Divergence)
    assert verdict.blocked is True
    assert verdict.reason == "reference_stale"


def test_missing_reference_blocks_and_never_guesses():
    verdict = check_divergence(100.00, None)
    assert verdict.blocked is True
    assert verdict.reason == "reference_missing"


def test_stale_fast_tick_blocks():
    verdict = check_divergence(100.00, 100.00, 9.0, 0.1)
    assert verdict.blocked is True
    assert verdict.reason == "fast_stale"


# -- The three staleness rules on the Coinbase anchor --------------------------


def _validator(clock, **kw):
    kw.setdefault("symbols", ["BTC"])
    kw.setdefault("clock", clock)
    return TickValidator(**kw)


def test_coinbase_ingress_ttl_drops_a_late_tick_with_a_counter():
    clock = _Clock()
    v = _validator(clock, max_staleness_ms=1000)
    assert v.process_tick("BTC", 100.0, clock.now) is True
    assert v.stale_drop_counts["BTC"] == 0
    clock.advance(1001)
    assert v.process_tick("BTC", 101.0, clock.now - 1001) is False
    assert v.stale_drop_counts["BTC"] == 1
    assert v.latest_ticks["BTC"].price == 100.0


def test_coinbase_future_skew_drops_a_tick_from_the_future():
    clock = _Clock()
    v = _validator(clock, max_future_skew_ms=500)
    assert v.process_tick("BTC", 100.0, clock.now) is True
    assert v.process_tick("BTC", 101.0, clock.now + 501) is False
    assert v.future_skew_drop_counts["BTC"] == 1
    assert v.stale_drop_counts["BTC"] == 0


def test_coinbase_monotonic_ordering_drops_an_older_tick():
    clock = _Clock()
    v = _validator(clock)
    assert v.process_tick("BTC", 100.0, clock.now) is True
    assert v.process_tick("BTC", 100.0, clock.now) is True  # duplicate send
    assert v.process_tick("BTC", 99.0, clock.now - 1) is False
    assert v.out_of_order_drop_counts["BTC"] == 1
    assert v.latest_ticks["BTC"].price == 100.0


def test_coinbase_read_time_expiry_serves_none_not_a_price():
    clock = _Clock()
    v = _validator(clock, max_staleness_ms=1000)
    assert v.fresh_price("BTC") is None
    v.process_tick("BTC", 100.0, clock.now)
    assert v.fresh_price("BTC") == 100.0
    clock.advance(1001)
    assert v.fresh_price("BTC") is None


def test_coinbase_anchor_price_goes_through_the_validator(monkeypatch):
    """The degraded anchor ingest path: stale tick -> None, counted."""
    import time as _time
    clock = _Clock(now_ms=int(_time.time() * 1000))
    validator = TickValidator(symbols=["BTC"], max_staleness_ms=1000,
                              max_future_skew_ms=500, clock=clock)
    monkeypatch.setattr(coinbase_reference, "_ANCHOR", validator)
    import coinbase_feed
    monkeypatch.setattr(coinbase_feed, "spot_with_age",
                        lambda symbol="BTC": (100.0, 0.0))
    assert coinbase_reference.anchor_price("BTC") == 100.0
    assert validator.stale_drop_counts["BTC"] == 0

    clock.advance(2001)  # the WS froze: read-time expiry, not a stale price
    monkeypatch.setattr(coinbase_feed, "spot_with_age",
                        lambda symbol="BTC": (100.0, 2.0))
    assert coinbase_reference.anchor_price("BTC") is None
    assert validator.stale_drop_counts["BTC"] == 1  # the frozen tick is counted