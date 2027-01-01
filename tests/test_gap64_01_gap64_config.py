#!/usr/bin/env python3
"""GAP64-01: config.py - the two public validators no test referenced yet.

Contract (from the module source):

validate_config_parity() -> bool
- DRY_RUN=True: compares config_hash() to DRY_REFERENCE_HASH (stripped).
  Match -> True and INFO "matches dry reference". Mismatch or empty reference
  -> WARNING "Config hash dry reference <missing|expected REF, actual HASH>;
  dry run continues" and still True (a dry run never refuses on hash drift).
- DRY_RUN=False: compares to LIVE_REFERENCE_HASH (stripped). Match -> True and
  INFO "matches live reference". Mismatch or empty -> ERROR
  "Config hash live reference ...; refusing live start" and False.

validate_credentials() -> None or raises ValueError
- Requires a non-empty KALSHI_KEY_ID and a private key source: either
  KALSHI_PRIVATE_KEY_CONTENT (the KALSHI_PRIVATE_KEY env value) or an existing
  KALSHI_KEY_FILE. Every problem is collected and raised as one ValueError
  starting "Kalshi credentials are missing or incomplete." with one line per
  problem; a missing KALSHI_KEY_FILE that points at a non-existent path adds
  its own error.
- Only the file's existence is checked, never its contents.

Fixtures: monkeypatched config globals (config_hash is stubbed to a sentinel
so parity tests do not depend on the ambient config) and a tmp key file.
The repo .env is loaded by config.py at import exactly as in production; no
assertion depends on ambient credential values.

DRY-only: no live network/keys/services, no production edits.

GAPS (pinned with xfail strict=False, not weakened, not fixed):
1. A whitespace-only KALSHI_KEY_ID passes the emptiness check (the globals are
   read raw, not stripped), so credentials validate with a meaningless key id.
2. An existing but empty KALSHI_KEY_FILE is accepted: the file's content is
   never read, so an empty PEM passes as a key.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

import config

HASH = "a1b2c3d4e5f60718"  # 16 hex chars, the config_hash() truncation
REF_UPPER = HASH.upper()  # genuinely different case for the case-sensitivity test
OTHER = "ffeeddccbbaa9988"


def _set_parity(monkeypatch, *, actual, dry_run, dry_ref="", live_ref=""):
    monkeypatch.setattr(config, "config_hash", lambda: actual)
    monkeypatch.setattr(config, "DRY_RUN", dry_run)
    monkeypatch.setattr(config, "DRY_REFERENCE_HASH", dry_ref)
    monkeypatch.setattr(config, "LIVE_REFERENCE_HASH", live_ref)


def _set_creds(monkeypatch, *, key_id, private="", key_file=""):
    monkeypatch.setattr(config, "KALSHI_KEY_ID", key_id)
    monkeypatch.setattr(config, "KALSHI_PRIVATE_KEY_CONTENT", private)
    monkeypatch.setattr(config, "KALSHI_KEY_FILE", key_file)


# ---------------------------------------------------------------------------
# validate_config_parity - dry run (warn and continue, never refuse)
# ---------------------------------------------------------------------------


class TestConfigParityDry:
    def test_matching_reference_returns_true(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=True, dry_ref=HASH)
        assert config.validate_config_parity() is True
        assert f"Config hash {HASH} matches dry reference" in caplog.text

    def test_mismatch_returns_true_and_warns(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=True, dry_ref=OTHER)
        assert config.validate_config_parity() is True
        assert f"Config hash dry reference expected {OTHER}, actual {HASH}" in caplog.text
        assert "dry run continues" in caplog.text

    def test_missing_reference_reports_missing(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=True, dry_ref="")
        assert config.validate_config_parity() is True
        assert "Config hash dry reference missing; dry run continues" in caplog.text

    def test_reference_is_stripped(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=True,
                    dry_ref=f"  {HASH}\n")
        assert config.validate_config_parity() is True
        assert f"Config hash {HASH} matches dry reference" in caplog.text

    def test_reference_is_case_sensitive(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=True,
                    dry_ref=REF_UPPER)
        assert config.validate_config_parity() is True  # dry never refuses
        assert "expected " + REF_UPPER + ", actual " + HASH in caplog.text

    def test_dry_ignores_live_reference(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=True, dry_ref=HASH,
                    live_ref="definitely-not-the-live-hash")
        assert config.validate_config_parity() is True
        assert "matches dry reference" in caplog.text
        assert "matches live reference" not in caplog.text


# ---------------------------------------------------------------------------
# validate_config_parity - live (refuse on mismatch or missing reference)
# ---------------------------------------------------------------------------


class TestConfigParityLive:
    def test_matching_reference_returns_true(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=False, live_ref=HASH)
        assert config.validate_config_parity() is True
        assert f"Config hash {HASH} matches live reference" in caplog.text

    def test_mismatch_returns_false_and_logs_error(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=False, live_ref=OTHER)
        assert config.validate_config_parity() is False
        assert (f"Config hash live reference expected {OTHER}, actual {HASH}; "
                "refusing live start") in caplog.text

    def test_missing_reference_returns_false(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=False, live_ref="")
        assert config.validate_config_parity() is False
        assert ("Config hash live reference missing; refusing live start"
                in caplog.text)

    def test_reference_is_stripped(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=False,
                    live_ref=f"\n {HASH} \t")
        assert config.validate_config_parity() is True
        assert f"Config hash {HASH} matches live reference" in caplog.text

    def test_live_ignores_dry_reference(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        _set_parity(monkeypatch, actual=HASH, dry_run=False, dry_ref=OTHER,
                    live_ref=HASH)
        assert config.validate_config_parity() is True
        assert "matches live reference" in caplog.text
        assert "dry reference" not in caplog.text


# ---------------------------------------------------------------------------
# config_hash() - the parity input (sanity: deterministic, hex, exclusions)
# ---------------------------------------------------------------------------


class TestConfigHash:
    def test_is_16_hex_chars(self):
        assert re.fullmatch(r"[0-9a-f]{16}", config.config_hash())

    def test_is_stable_across_calls(self):
        assert config.config_hash() == config.config_hash()

    def test_excludes_dry_run(self, monkeypatch):
        before = config.config_hash()
        monkeypatch.setattr(config, "DRY_RUN", not config.DRY_RUN)
        assert config.config_hash() == before

    def test_excludes_key_named_globals(self, monkeypatch):
        before = config.config_hash()
        monkeypatch.setattr(config, "DELTA_TEST_KEY_SENTINEL", "not-a-config",
                        raising=False)
        assert config.config_hash() == before

    def test_includes_material_global(self, monkeypatch):
        before = config.config_hash()
        monkeypatch.setattr(config, "DELTA_TEST_SENTINEL", 1, raising=False)
        assert config.config_hash() != before


# ---------------------------------------------------------------------------
# validate_credentials()
# ---------------------------------------------------------------------------


class TestValidateCredentials:
    def test_complete_credentials_ok(self, monkeypatch):
        _set_creds(monkeypatch, key_id="kid", private="-----BEGIN KEY-----")
        assert config.validate_credentials() is None

    def test_key_file_only_ok(self, monkeypatch, tmp_path):
        key = tmp_path / "kalshi_key.pem"
        key.write_text("-----BEGIN KEY-----\n")
        _set_creds(monkeypatch, key_id="kid", key_file=str(key))
        assert config.validate_credentials() is None

    def test_missing_key_id_raises(self, monkeypatch):
        _set_creds(monkeypatch, key_id="", private="PEM")
        with pytest.raises(ValueError) as exc:
            config.validate_credentials()
        message = str(exc.value)
        assert message.startswith("Kalshi credentials are missing or incomplete.")
        assert "KALSHI_KEY_ID is empty" in message
        assert "Get your key ID from the Kalshi dashboard" in message

    def test_missing_key_sources_raises(self, monkeypatch):
        _set_creds(monkeypatch, key_id="kid", private="", key_file="")
        with pytest.raises(ValueError) as exc:
            config.validate_credentials()
        message = str(exc.value)
        assert "No Kalshi private key found" in message
        assert "KALSHI_PRIVATE_KEY" in message
        assert "KALSHI_KEY_FILE" in message

    def test_key_file_missing_raises(self, monkeypatch, tmp_path):
        missing = tmp_path / "does-not-exist.pem"
        _set_creds(monkeypatch, key_id="kid", key_file=str(missing))
        with pytest.raises(ValueError) as exc:
            config.validate_credentials()
        message = str(exc.value)
        assert "KALSHI_KEY_FILE is set to" in message
        assert str(missing) in message
        assert "does not exist" in message

    def test_empty_string_key_file_counts_as_no_source(self, monkeypatch):
        # "" is falsy, so it is not a key source; the private key must carry it
        _set_creds(monkeypatch, key_id="kid", private="", key_file="")
        with pytest.raises(ValueError) as exc:
            config.validate_credentials()
        assert "No Kalshi private key found" in str(exc.value)

    def test_multiple_errors_are_combined(self, monkeypatch):
        _set_creds(monkeypatch, key_id="", private="", key_file="")
        with pytest.raises(ValueError) as exc:
            config.validate_credentials()
        message = str(exc.value)
        assert "KALSHI_KEY_ID is empty" in message
        assert "No Kalshi private key found" in message

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): a whitespace-only KALSHI_KEY_ID passes the emptiness "
        "check because the globals are read raw (no strip), so credentials "
        "validate with a meaningless key id. If this XPASSes the gap is closed "
        "and the assertion becomes the contract."))
    def test_whitespace_key_id_rejected(self, monkeypatch):
        # GAP: the globals are read raw, so "   " is truthy and passes the
        # emptiness check; credentials should reject a whitespace key id.
        _set_creds(monkeypatch, key_id="   ", private="PEM")
        with pytest.raises(ValueError) as exc:
            config.validate_credentials()
        assert "KALSHI_KEY_ID is empty" in str(exc.value)

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): an existing but empty KALSHI_KEY_FILE is accepted "
        "because the file's content is never read; validate_credentials should "
        "reject an empty key file. If this XPASSes the gap is closed and the "
        "assertion becomes the contract."))
    def test_existing_empty_key_file_rejected(self, monkeypatch, tmp_path):
        # GAP: the file's content is never read, so an empty PEM passes as a
        # key source; validate_credentials should reject an empty key file.
        empty = tmp_path / "empty.pem"
        empty.write_text("")
        _set_creds(monkeypatch, key_id="kid", key_file=str(empty))
        with pytest.raises(ValueError):
            config.validate_credentials()