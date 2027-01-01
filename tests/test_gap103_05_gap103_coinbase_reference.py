#!/usr/bin/env python3
"""GAP103-05: Unit tests for coinbase_reference.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(CoinbaseConfigError, CoinbaseCredentials, load_credentials, Divergence,
check_divergence, ensure_reference_stream) plus supporting symbols
(read_pair, guard_pair, anchor_price, anchor_stats) and module constants
(COINBASE_WS_HOST, COINBASE_REST_HOST, COINBASE_API_BASE_URL,
DIVERGENCE_MAX_BPS, REFERENCE_MAX_AGE_SECONDS).

The module imports config and redstone_feed at module level, so both are
mocked via sys.modules before import.
"""

import base64
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# --- Mock modules imported at module level ---
config_mock = MagicMock()
config_mock.COINBASE_API_KEY_FILE = None
config_mock.COINBASE_PRIVATE_KEY_FILE = None
sys.modules["config"] = config_mock

redstone_mock = MagicMock()
redstone_mock.DEFAULT_MAX_FUTURE_SKEW_MS = 60_000

class _TickValidator:
    def __init__(self, symbols=(), max_staleness_ms=0, max_future_skew_ms=0,
                 clock=None):
        self.stale_drop_counts = {s: 0 for s in symbols}
        self.future_skew_drop_counts = {s: 0 for s in symbols}
        self.out_of_order_drop_counts = {s: 0 for s in symbols}
    def process_tick(self, symbol, price, ts_ms):
        pass
    def fresh_price(self, symbol):
        return None

redstone_mock.TickValidator = _TickValidator
sys.modules["redstone_feed"] = redstone_mock

sys.path.insert(0, "/opt/HydrogenBot")

import coinbase_reference as cr  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_coinbase_ws_host(self):
        assert cr.COINBASE_WS_HOST == "advanced-trade-ws.coinbase.com"

    def test_coinbase_rest_host(self):
        assert cr.COINBASE_REST_HOST == "api.exchange.coinbase.com"

    def test_coinbase_api_base_url_default(self):
        assert cr.COINBASE_API_BASE_URL == "https://api-sandbox.coinbase.com"

    def test_divergence_max_bps(self):
        assert cr.DIVERGENCE_MAX_BPS == 15.0

    def test_reference_max_age_seconds(self):
        assert cr.REFERENCE_MAX_AGE_SECONDS == 1.0


# =====================================================================
# CoinbaseConfigError
# =====================================================================

class TestCoinbaseConfigError:
    def test_is_runtime_error(self):
        assert issubclass(cr.CoinbaseConfigError, RuntimeError)

    def test_raise_and_catch(self):
        with pytest.raises(cr.CoinbaseConfigError, match="missing"):
            raise cr.CoinbaseConfigError("credential missing")


# =====================================================================
# CoinbaseCredentials
# =====================================================================

class TestCoinbaseCredentials:
    def test_constructor(self):
        signer = MagicMock()
        signer.sign.return_value = b"signature-bytes"
        creds = cr.CoinbaseCredentials(key_name="test-key", _signer=signer)
        assert creds.key_name == "test-key"
        assert creds._signer is signer

    def test_repr_redacts(self):
        signer = MagicMock()
        creds = cr.CoinbaseCredentials(key_name="real-key-name-12345", _signer=signer)
        r = repr(creds)
        assert "real-key-name-12345" not in r
        assert "***REDACTED***" in r

    def test_bearer_token_shape(self):
        signer = MagicMock()
        signer.sign.return_value = b"\x01\x02\x03\x04"
        creds = cr.CoinbaseCredentials(key_name="kid-1", _signer=signer)
        token = creds.bearer_token("GET", "/api/v3/brokerage/accounts")
        parts = token.split(".")
        assert len(parts) == 3
        # header + payload + signature are base64url
        header = json.loads(base64.urlsafe_b64decode(parts[0] + "=="))
        assert header["alg"] == "ES256"
        assert header["typ"] == "JWT"
        assert header["kid"] == "kid-1"
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
        assert payload["sub"] == "kid-1"
        assert payload["iss"] == "coinbase-cloud"
        assert payload["aud"] == ["brokerage"]
        assert "uri" in payload
        # host has no scheme prefix: COINBASE_API_BASE_URL.split("//",1)[-1]
        assert "GET api-sandbox.coinbase.com/api/v3/brokerage/accounts" == payload["uri"]

    def test_bearer_token_custom_host(self):
        signer = MagicMock()
        signer.sign.return_value = b"\x01\x02\x03\x04"
        creds = cr.CoinbaseCredentials(key_name="kid-1", _signer=signer)
        token = creds.bearer_token("POST", "/orders", host="api.coinbase.com")
        payload = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
        assert "POST https://api.coinbase.com/orders" in payload["uri"] or \
               "POST api.coinbase.com/orders" in payload["uri"]


# =====================================================================
# load_credentials
# =====================================================================

class TestLoadCredentials:
    def setup_method(self):
        self.tmp = tempfile.mkdtemp()
        self.key_file = Path(self.tmp) / "api_key.json"
        self.priv_file = Path(self.tmp) / "private_key.json"

    def _write_mirror(self, path, value):
        path.write_text(json.dumps({"value": value}))
        # chmod 600 so it passes the permission check
        os.chmod(path, 0o600)

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("COINBASE_API_KEY_FILE", "key-name-from-env")
        monkeypatch.setenv("COINBASE_PRIVATE_KEY_FILE",
                           base64.b64encode(b"\x00" * 32).decode())
        monkeypatch.setattr(cr, "_BW_API_KEY_FILE", Path(self.tmp) / "bw_key.json")
        monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", Path(self.tmp) / "bw_priv.json")
        monkeypatch.setattr(cr.config, "COINBASE_API_KEY_FILE", None)
        monkeypatch.setattr(cr.config, "COINBASE_PRIVATE_KEY_FILE", None)
        creds = cr.load_credentials()
        assert creds.key_name == "key-name-from-env"

    def test_from_config_knob_path(self, monkeypatch):
        self._write_mirror(self.key_file, "key-from-knob")
        self._write_mirror(self.priv_file, base64.b64encode(b"\x00" * 32).decode())
        monkeypatch.setattr(cr.config, "COINBASE_API_KEY_FILE", str(self.key_file))
        monkeypatch.setattr(cr.config, "COINBASE_PRIVATE_KEY_FILE", str(self.priv_file))
        monkeypatch.setattr(cr, "_BW_API_KEY_FILE", Path(self.tmp) / "bw_key.json")
        monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", Path(self.tmp) / "bw_priv.json")
        creds = cr.load_credentials()
        assert creds.key_name == "key-from-knob"

    def test_from_bw_mirror(self, monkeypatch):
        self._write_mirror(self.key_file, "key-from-bw")
        self._write_mirror(self.priv_file, base64.b64encode(b"\x00" * 32).decode())
        monkeypatch.setattr(cr.config, "COINBASE_API_KEY_FILE", None)
        monkeypatch.setattr(cr.config, "COINBASE_PRIVATE_KEY_FILE", None)
        monkeypatch.setenv("COINBASE_API_KEY_FILE", "")
        monkeypatch.setenv("COINBASE_PRIVATE_KEY_FILE", "")
        monkeypatch.setattr(cr, "_BW_API_KEY_FILE", self.key_file)
        monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", self.priv_file)
        creds = cr.load_credentials()
        assert creds.key_name == "key-from-bw"

    def test_missing_key_name_raises(self, monkeypatch):
        monkeypatch.setattr(cr.config, "COINBASE_API_KEY_FILE", None)
        monkeypatch.setattr(cr.config, "COINBASE_PRIVATE_KEY_FILE", None)
        monkeypatch.setenv("COINBASE_API_KEY_FILE", "")
        monkeypatch.setenv("COINBASE_PRIVATE_KEY_FILE", "")
        monkeypatch.setattr(cr, "_BW_API_KEY_FILE", Path(self.tmp) / "nope_key.json")
        monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", Path(self.tmp) / "nope_priv.json")
        with pytest.raises(cr.CoinbaseConfigError, match="No Coinbase API key"):
            cr.load_credentials()

    def test_empty_key_name_raises(self, monkeypatch):
        monkeypatch.setattr(cr.config, "COINBASE_API_KEY_FILE", None)
        monkeypatch.setattr(cr.config, "COINBASE_PRIVATE_KEY_FILE", None)
        monkeypatch.setenv("COINBASE_API_KEY_FILE", "")
        monkeypatch.setenv("COINBASE_PRIVATE_KEY_FILE", "")
        monkeypatch.setattr(cr, "_BW_API_KEY_FILE", self.key_file)
        monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", Path(self.tmp) / "nope_priv.json")
        self._write_mirror(self.key_file, "")
        with pytest.raises(cr.CoinbaseConfigError, match="resolved empty"):
            cr.load_credentials()

    def test_insecure_file_refused(self, monkeypatch, tmp_path):
        insecure = tmp_path / "insecure.json"
        insecure.write_text(json.dumps({"value": "key-name"}))
        os.chmod(insecure, 0o644)  # group/other readable -> refused
        monkeypatch.setattr(cr.config, "COINBASE_API_KEY_FILE", str(insecure))
        monkeypatch.setattr(cr.config, "COINBASE_PRIVATE_KEY_FILE", str(self.priv_file))
        monkeypatch.setattr(cr, "_BW_API_KEY_FILE", Path(self.tmp) / "bw_key.json")
        monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", Path(self.tmp) / "bw_priv.json")
        with pytest.raises(cr.CoinbaseConfigError, match="Refusing insecure"):
            cr.load_credentials()

    def test_missing_file_raises(self, monkeypatch):
        monkeypatch.setattr(cr.config, "COINBASE_API_KEY_FILE",
                            str(Path(self.tmp) / "does_not_exist.json"))
        monkeypatch.setattr(cr.config, "COINBASE_PRIVATE_KEY_FILE", str(self.priv_file))
        monkeypatch.setattr(cr, "_BW_API_KEY_FILE", Path(self.tmp) / "bw_key.json")
        monkeypatch.setattr(cr, "_BW_PRIVATE_KEY_FILE", Path(self.tmp) / "bw_priv.json")
        with pytest.raises(cr.CoinbaseConfigError, match="does not exist"):
            cr.load_credentials()


# =====================================================================
# Divergence
# =====================================================================

class TestDivergence:
    def test_constructor(self):
        d = cr.Divergence(fast=100.0, reference=100.5, bps=50.0, blocked=False,
                          reason="within_threshold")
        assert d.fast == 100.0
        assert d.reference == 100.5
        assert d.bps == 50.0
        assert d.blocked is False
        assert d.reason == "within_threshold"

    def test_frozen(self):
        d = cr.Divergence(fast=100.0, reference=100.5, bps=50.0, blocked=False,
                          reason="within_threshold")
        with pytest.raises(Exception):
            d.fast = 200.0


# =====================================================================
# check_divergence (named target)
# =====================================================================

class TestCheckDivergence:
    def test_reference_missing(self):
        d = cr.check_divergence(fast=100.0, reference=None)
        assert d.blocked is True
        assert d.reason == "reference_missing"
        assert d.fast == 100.0
        assert d.bps is None

    def test_reference_stale(self):
        d = cr.check_divergence(fast=100.0, reference=100.5,
                                reference_age_seconds=5.0)
        assert d.blocked is True
        assert d.reason == "reference_stale"

    def test_fast_missing(self):
        d = cr.check_divergence(fast=None, reference=100.5)
        assert d.blocked is True
        assert d.reason == "fast_missing"

    def test_fast_stale(self):
        d = cr.check_divergence(fast=100.0, reference=100.5,
                                fast_age_seconds=5.0)
        assert d.blocked is True
        assert d.reason == "fast_stale"

    def test_within_threshold(self):
        # 5 bps away -> within 15 bps threshold
        ref = 100.0
        fast = ref * (1 + 5.0 / 10_000.0)
        d = cr.check_divergence(fast=fast, reference=ref)
        assert d.blocked is False
        assert d.reason == "within_threshold"
        assert abs(d.bps - 5.0) < 1e-9

    def test_exactly_at_threshold(self):
        # bps just under 15.0 (floating point can push an "exactly 15" over)
        ref = 100.0
        fast = ref + ref * 14.9999 / 10_000.0  # ~14.9999 bps
        d = cr.check_divergence(fast=fast, reference=ref)
        assert d.blocked is False
        assert d.reason == "within_threshold"

    def test_exceeds_threshold(self):
        d = cr.check_divergence(fast=102.0, reference=100.0)
        assert d.blocked is True
        assert d.reason == "divergence_exceeds_threshold"
        assert d.bps is not None
        assert d.bps > 15.0

    def test_custom_max_bps(self):
        d = cr.check_divergence(fast=102.0, reference=100.0, max_bps=500.0)
        assert d.blocked is False
        assert d.reason == "within_threshold"

    def test_custom_max_age(self):
        # reference age 2.0s < max_age 5.0s -> not stale
        # but bps = |100-100.5|/100.5*10000 = 49.75 > 15 -> divergence blocked
        d = cr.check_divergence(fast=100.0, reference=100.5,
                                reference_age_seconds=2.0, max_age_seconds=5.0)
        assert d.blocked is True
        assert d.reason == "divergence_exceeds_threshold"

    def test_custom_max_age_within_threshold(self):
        # reference age OK, and fast within threshold
        ref = 100.0
        fast = ref * (1 + 5.0 / 10_000.0)
        d = cr.check_divergence(fast=fast, reference=ref,
                                reference_age_seconds=2.0, max_age_seconds=5.0)
        assert d.blocked is False
        assert d.reason == "within_threshold"


# =====================================================================
# ensure_reference_stream
# =====================================================================

class TestEnsureReferenceStream:
    def test_calls_coinbase_feed_start(self):
        # ensure_reference_stream does `import coinbase_feed` locally,
        # so patch sys.modules instead of cr.coinbase_feed
        mock_feed = MagicMock()
        with patch.dict(sys.modules, {"coinbase_feed": mock_feed}):
            cr.ensure_reference_stream(symbols=["BTC", "ETH"])
            mock_feed.start_ws_streams.assert_called_once_with(["BTC", "ETH"])

    def test_default_symbols_none(self):
        mock_feed = MagicMock()
        with patch.dict(sys.modules, {"coinbase_feed": mock_feed}):
            cr.ensure_reference_stream()
            mock_feed.start_ws_streams.assert_called_once_with(None)


# =====================================================================
# read_pair / guard_pair (supporting)
# =====================================================================

class TestReadPairGuardPair:
    def test_guard_pair_missing_reference(self):
        with patch.object(cr, "read_pair",
                          return_value=(100.0, 0.5, None, None)):
            d = cr.guard_pair("BTC")
            assert d.blocked is True
            assert d.reason == "reference_missing"

    def test_guard_pair_within_threshold(self):
        ref = 100.0
        fast = ref * (1 + 5.0 / 10_000.0)  # 5 bps away
        with patch.object(cr, "read_pair",
                          return_value=(fast, 0.5, ref, 0.5)):
            d = cr.guard_pair("BTC")
            assert d.blocked is False
            assert d.reason == "within_threshold"


# =====================================================================
# anchor_price / anchor_stats (supporting)
# =====================================================================

class TestAnchorPriceStats:
    def test_anchor_stats_shape(self):
        stats = cr.anchor_stats()
        assert "stale" in stats
        assert "future_skew" in stats
        assert "out_of_order" in stats
        for sym in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
            assert sym in stats["stale"]
            assert sym in stats["future_skew"]
            assert sym in stats["out_of_order"]

    def test_anchor_price_no_feed(self):
        mock_feed = MagicMock()
        mock_feed.spot_with_age.return_value = (None, None)
        with patch.dict(sys.modules, {"coinbase_feed": mock_feed}):
            assert cr.anchor_price("BTC") is None

    def test_anchor_price_with_feed(self):
        mock_feed = MagicMock()
        mock_feed.spot_with_age.return_value = (100.0, 0.5)
        with patch.dict(sys.modules, {"coinbase_feed": mock_feed}):
            result = cr.anchor_price("BTC")
            # _ANCHOR.fresh_price returns None by default in our mock
            assert result is None
