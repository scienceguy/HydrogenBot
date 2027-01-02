"""GAP108-09: third-pass edge audit of n8n_webhook_auth.py.

Existing primary-surface coverage (not duplicated here):
  * tests/test_n1_webhook_auth.py - sign/verify roundtrip, wrong secret,
    replay, stale/future timestamps, NonceStore ttl/cap, preflight distinct
    and duplicate secrets.
  * tests/test_gap46_13_gap46_n8n_webhook_auth_hmac.py - valid/tampered
    signatures, missing secret fail-closed, nonce replay/expiry, the
    +/-60s freshness boundary.

New edges only, no duplicate test names:

PINNED GAPS
G1  verify_request(timestamp_ms=inf, ...) raises OverflowError from int(ts)
    instead of returning (False, "bad timestamp"); the docstring promises
    "Never raises".
G2  verify_request with a non-string nonce (int 123) and a valid signature
    raises TypeError in NonceStore.check_and_mark instead of the documented
    "replayed or malformed nonce" rejection.
G3  verify_request with a non-string signature (bytes or int) raises
    TypeError from hmac.compare_digest instead of "signature mismatch".
G4  NonceStore(ttl_ms=-1) accepts a replay: the negative cutoff prunes the
    just-marked nonce, disabling replay protection.
G5  NonceStore(max_entries=0) accepts a replay: the entry is marked and
    immediately evicted, so every nonce looks fresh.
G6  NonceStore.check_and_mark with now_ms=inf/nan raises OverflowError/
    ValueError instead of returning False (fail-closed).
G7  preflight_control_secrets([]) returns (True, "ok"), a vacuous pass.
    Reachable through inject_n8n_workflows when CONTROL_SENDERS_ENV is empty
    (control.allowed_senders() returns an empty frozenset), so installation
    proceeds with no control identity.
G8  A whitespace-only per-identity env secret ("   ") is accepted as the
    secret, while the same whitespace in a secret file is stripped to empty
    and rejected - inconsistent normalization.

BOUNDARY PINS (correct behaviour, not gaps)
B1  Nonce length 256 accepted / 257 rejected through verify_request.
B2  check_freshness=False accepts a stale timestamp (documented drain use).
B3  A NaN timestamp fails closed with (False, "bad timestamp"); inf does
    not, which is G1.
"""
import os

import pytest

import config
import n8n_webhook_auth
from n8n_webhook_auth import NonceStore, sign_body, verify_request


NOW_MS = 1_764_720_000_000
BODY = '{"a":1}'
NONCE = "abcd1234"


@pytest.fixture
def clean_secrets(monkeypatch):
    """Isolate from real env/config secrets; global secret only."""
    for suffix in ("OPERATOR", "N8N", "CODING_AGENT"):
        monkeypatch.delenv(f"SUPERBOT_WEBHOOK_SECRET_{suffix}", raising=False)
        monkeypatch.delenv(f"SUPERBOT_WEBHOOK_SECRET_{suffix}_FILE", raising=False)
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_FILE", raising=False)
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "test-secret")


class TestNonFiniteTimestamp:
    def test_infinite_timestamp_raises_overflow_error(self, clean_secrets):
        # G1
        sig = sign_body(NOW_MS, NONCE, BODY)
        with pytest.raises(OverflowError):
            verify_request(float("inf"), NONCE, BODY, sig, now_ms=NOW_MS)

    def test_nan_timestamp_fails_closed(self, clean_secrets):
        # B3
        sig = sign_body(NOW_MS, NONCE, BODY)
        ok, reason = verify_request(float("nan"), NONCE, BODY, sig, now_ms=NOW_MS)
        assert ok is False
        assert reason == "bad timestamp"


class TestNonStringNonce:
    def test_non_string_nonce_raises_type_error(self, clean_secrets):
        # G2
        sig = sign_body(NOW_MS, 123, BODY)
        with pytest.raises(TypeError):
            verify_request(
                NOW_MS, 123, BODY, sig, now_ms=NOW_MS, store=NonceStore()
            )


class TestNonStringSignature:
    @pytest.mark.parametrize("bad_signature", [b"00" * 32, 123])
    def test_non_string_signature_raises_type_error(
        self, clean_secrets, bad_signature
    ):
        # G3
        sig = sign_body(NOW_MS, NONCE, BODY)
        with pytest.raises(TypeError):
            verify_request(
                NOW_MS, NONCE, BODY, bad_signature, now_ms=NOW_MS, store=NonceStore()
            )


class TestNonceStoreBrokenLimits:
    def test_negative_ttl_accepts_replay(self, clean_secrets):
        # G4
        store = NonceStore(ttl_ms=-1)
        assert store.check_and_mark(NONCE, 100000) is True
        assert store.check_and_mark(NONCE, 100001) is True  # replay accepted

    def test_zero_capacity_accepts_replay(self, clean_secrets):
        # G5
        store = NonceStore(max_entries=0)
        assert store.check_and_mark(NONCE, 100000) is True
        assert store.check_and_mark(NONCE, 100001) is True  # replay accepted


class TestNonFiniteClock:
    @pytest.mark.parametrize(
        "bad_now, exc",
        [(float("inf"), OverflowError), (float("nan"), ValueError)],
    )
    def test_non_finite_now_ms_raises_instead_of_failing_closed(self, bad_now, exc):
        # G6
        store = NonceStore()
        with pytest.raises(exc):
            store.check_and_mark(NONCE, bad_now)


class TestNonceLengthBoundary:
    def test_256_accepted_257_rejected(self, clean_secrets):
        # B1
        nonce256 = "ab" * 128
        nonce257 = nonce256 + "cd"
        ok, reason = verify_request(
            NOW_MS,
            nonce256,
            BODY,
            sign_body(NOW_MS, nonce256, BODY),
            now_ms=NOW_MS,
            store=NonceStore(),
        )
        assert ok is True
        assert reason == "ok"

        ok2, reason2 = verify_request(
            NOW_MS,
            nonce257,
            BODY,
            sign_body(NOW_MS, nonce257, BODY),
            now_ms=NOW_MS,
            store=NonceStore(),
        )
        assert ok2 is False
        assert "malformed" in reason2


class TestCheckFreshnessDisabled:
    def test_check_freshness_false_accepts_stale_timestamp(self, clean_secrets):
        # B2
        stale = NOW_MS - 600_000
        ok, reason = verify_request(
            stale,
            NONCE,
            BODY,
            sign_body(stale, NONCE, BODY),
            now_ms=NOW_MS,
            check_freshness=False,
        )
        assert ok is True
        assert reason == "ok"


class TestPreflightEmpty:
    def test_preflight_empty_identities_passes_vacuously(self):
        # G7
        ok, reason = n8n_webhook_auth.preflight_control_secrets([])
        assert ok is True
        assert reason == "ok"


class TestWhitespaceSecret:
    def test_whitespace_only_env_secret_accepted_while_file_is_rejected(
        self, clean_secrets, monkeypatch, tmp_path
    ):
        # G8
        monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET_OPERATOR", "   ")
        assert n8n_webhook_auth._secret_bytes("operator") == b"   "

        secret_file = tmp_path / "operator_secret"
        secret_file.write_text("   \n")
        os.chmod(secret_file, 0o600)
        monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_OPERATOR", raising=False)
        monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET_OPERATOR_FILE", str(secret_file))
        with pytest.raises(RuntimeError):
            n8n_webhook_auth._secret_bytes("operator")