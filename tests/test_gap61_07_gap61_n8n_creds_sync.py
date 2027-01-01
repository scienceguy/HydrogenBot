#!/usr/bin/env python3
"""Unit tests for scripts/n8n_creds_sync.py - DRY-only, pure/mocked fixtures."""

import argparse
import base64
import json
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import n8n_creds_sync as mod


class TestHeaderFor:
    """Tests for header_for function."""

    def test_kalshi_private_key(self):
        assert mod.header_for("Kalshi RSA Private Key") == ("KALSHI_PRIVATE_KEY", "")
        assert mod.header_for("kalshi private key") == ("KALSHI_PRIVATE_KEY", "")

    def test_kalshi_access_key(self):
        assert mod.header_for("Kalshi Access Key") == ("KALSHI-ACCESS-KEY", "")
        assert mod.header_for("kalshi key id") == ("KALSHI-ACCESS-KEY", "")

    def test_known_mappings(self):
        assert mod.header_for("supabase") == ("apikey", "")
        assert mod.header_for("n8n api") == ("X-N8N-API-KEY", "")
        assert mod.header_for("binance") == ("X-MBX-APIKEY", "")
        assert mod.header_for("coingecko") == ("x-cg-demo-api-key", "")
        assert mod.header_for("ngrok") == ("Authorization", "Bearer ")

    def test_case_insensitive(self):
        assert mod.header_for("SUPABASE") == ("apikey", "")
        assert mod.header_for("N8N API") == ("X-N8N-API-KEY", "")
        assert mod.header_for("Binance") == ("X-MBX-APIKEY", "")

    def test_substring_match(self):
        assert mod.header_for("my supabase key") == ("apikey", "")
        assert mod.header_for("binance api key") == ("X-MBX-APIKEY", "")

    def test_first_match_wins(self):
        # HEADER_MAP order: supabase, n8n api, binance, coingecko, ngrok
        assert mod.header_for("supabase n8n api") == ("apikey", "")

    def test_default_fallback(self):
        assert mod.header_for("openai") == mod.DEFAULT_HEADER
        assert mod.header_for("anthropic") == mod.DEFAULT_HEADER
        assert mod.header_for("random_provider") == mod.DEFAULT_HEADER
        assert mod.DEFAULT_HEADER == ("Authorization", "Bearer ")


class TestIsoNow:
    """Tests for iso_now function."""

    def test_format(self):
        result = mod.iso_now()
        # Format: YYYY-MM-DDTHH:MM:SS.mmmZ (milliseconds, ends with Z)
        assert result.endswith("Z")
        assert "." in result
        assert "+" not in result  # Not ISO format with +00:00

    def test_parsable(self):
        result = mod.iso_now()
        # Should be parsable by datetime.fromisoformat if we replace Z with +00:00
        parsed = datetime.fromisoformat(result.replace("Z", "+00:00"))
        assert parsed.tzinfo == timezone.utc

    def test_millisecond_precision(self):
        result = mod.iso_now()
        # Should have exactly 3 decimal places for milliseconds
        parts = result.split(".")
        assert len(parts) == 2
        ms_part = parts[1].rstrip("Z")
        assert len(ms_part) == 3


class TestEncryptValue:
    """Tests for encrypt_value function."""

    def test_encrypt_decrypt_roundtrip(self):
        key = os.urandom(32)
        plaintext = "test-secret-value"
        encrypted = mod.encrypt_value(plaintext, key)

        # Decrypt to verify
        encrypted_bytes = base64.b64decode(encrypted)
        nonce = encrypted_bytes[:12]
        ciphertext = encrypted_bytes[12:]
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        decrypted = AESGCM(key).decrypt(nonce, ciphertext, None).decode()
        assert decrypted == plaintext

    def test_different_nonce_each_call(self):
        key = os.urandom(32)
        plaintext = "test"
        enc1 = mod.encrypt_value(plaintext, key)
        enc2 = mod.encrypt_value(plaintext, key)
        # Same plaintext should produce different ciphertext (different nonce)
        assert enc1 != enc2

    def test_empty_string(self):
        key = os.urandom(32)
        encrypted = mod.encrypt_value("", key)
        encrypted_bytes = base64.b64decode(encrypted)
        assert len(encrypted_bytes) >= 12  # At least nonce

    def test_unicode_string(self):
        key = os.urandom(32)
        plaintext = "café 🔐 secret"
        encrypted = mod.encrypt_value(plaintext, key)
        encrypted_bytes = base64.b64decode(encrypted)
        nonce = encrypted_bytes[:12]
        ciphertext = encrypted_bytes[12:]
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        decrypted = AESGCM(key).decrypt(nonce, ciphertext, None).decode()
        assert decrypted == plaintext


class TestLoadEncryptionKey:
    """Tests for load_encryption_key function."""

    @patch("n8n_creds_sync.N8N_CONFIG")
    @patch("n8n_creds_sync.base64.b64decode")
    def test_derives_key(self, mock_b64decode, mock_config):
        # Setup: mock config file read
        raw_key = base64.b64encode(b"x" * 32).decode()
        mock_config.read_text.return_value = json.dumps({"encryptionKey": raw_key})
        mock_b64decode.return_value = b"x" * 32

        # Call
        key = mod.load_encryption_key()

        # Verify: HKDF derived 32 bytes
        assert len(key) == 32
        mock_b64decode.assert_called_once_with(raw_key)

    @patch("n8n_creds_sync.N8N_CONFIG")
    def test_config_not_found(self, mock_config):
        mock_config.read_text.side_effect = FileNotFoundError()
        with pytest.raises(FileNotFoundError):
            mod.load_encryption_key()


class TestReadMirrorJson:
    """Tests for _read_mirror_json function."""

    def test_reads_valid_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            path.write_text('{"key": "value"}')
            path.chmod(0o600)

            result = mod._read_mirror_json(path)
            assert result == {"key": "value"}

    def test_rejects_insecure_permissions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            path.write_text('{"key": "value"}')
            path.chmod(0o644)  # World-readable

            with pytest.raises(RuntimeError, match="insecure permissions"):
                mod._read_mirror_json(path)

    def test_rejects_group_readable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            path.write_text('{"key": "value"}')
            path.chmod(0o640)  # Group readable

            with pytest.raises(RuntimeError, match="insecure permissions"):
                mod._read_mirror_json(path)


class TestLoadMirror:
    """Tests for load_mirror function."""

    @patch("n8n_creds_sync._read_mirror_json")
    def test_loads_multiple_entries(self, mock_read):
        # Mock index.json
        mock_read.side_effect = [
            [{"file": "secret1.json", "name": "supabase", "n8n_name": "Supabase"},
             {"file": "secret2.json", "name": "binance", "n8n_name": "Binance"}],
            {"value": "  supa-key  ", "name": "supabase", "n8n_name": "Supabase"},
            {"value": "  binance-key  ", "name": "binance", "n8n_name": "Binance"},
        ]

        result = mod.load_mirror()

        assert len(result) == 2
        assert result[0]["name"] == "Supabase"
        assert result[0]["type"] == "httpHeaderAuth"
        assert result[0]["data"]["name"] == "apikey"
        assert result[0]["data"]["value"] == "supa-key"

        assert result[1]["name"] == "Binance"
        assert result[1]["data"]["name"] == "X-MBX-APIKEY"
        assert result[1]["data"]["value"] == "binance-key"

    @patch("n8n_creds_sync._read_mirror_json")
    def test_skips_empty_values(self, mock_read):
        mock_read.side_effect = [
            [{"file": "secret1.json", "name": "valid"},
             {"file": "secret2.json", "name": "empty"}],
            {"value": "  valid-key  ", "name": "valid"},
            {"value": "   ", "name": "empty"},  # whitespace only
        ]

        result = mod.load_mirror()
        assert len(result) == 1
        assert result[0]["name"] == "valid"

    @patch("n8n_creds_sync._read_mirror_json")
    def test_skips_missing_value_key(self, mock_read):
        mock_read.side_effect = [
            [{"file": "secret1.json", "name": "no-value"}],
            {"name": "no-value"},  # no "value" key
        ]

        result = mod.load_mirror()
        assert len(result) == 0

    @patch("n8n_creds_sync._read_mirror_json")
    def test_uses_name_fallback_when_no_n8n_name(self, mock_read):
        mock_read.side_effect = [
            [{"file": "secret1.json", "name": "openai"}],
            {"value": "sk-test", "name": "openai"},
        ]

        result = mod.load_mirror()
        assert len(result) == 1
        assert result[0]["name"] == "openai"


class TestCmdList:
    """Tests for cmd_list function."""

    @patch("n8n_creds_sync._read_mirror_json")
    @patch("n8n_creds_sync.STORE", new_callable=MagicMock)
    def test_lists_mirror_items(self, mock_store, mock_read):
        mock_store.__truediv__.return_value.exists.return_value = True
        mock_read.return_value = [
            {"name": "supabase", "n8n_name": "Supabase"},
            {"name": "binance", "n8n_name": "Binance API"},
        ]

        with patch("builtins.print") as mock_print:
            result = mod.cmd_list()

        assert result == 0
        mock_print.assert_any_call("  Supabase")
        mock_print.assert_any_call("  Binance API")

    @patch("n8n_creds_sync._read_mirror_json")
    @patch("n8n_creds_sync.STORE", new_callable=MagicMock)
    def test_returns_1_when_no_mirror(self, mock_store, mock_read):
        mock_store.__truediv__.return_value.exists.return_value = False

        with patch("builtins.print") as mock_print:
            result = mod.cmd_list()

        assert result == 1
        mock_print.assert_called_once()


class TestCredentialColumns:
    """Tests for _credential_columns function."""

    def test_reads_columns_from_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("""
                CREATE TABLE credentials_entity (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    data TEXT,
                    type TEXT,
                    createdAt TEXT,
                    updatedAt TEXT,
                    isManaged INTEGER,
                    isGlobal INTEGER,
                    isResolvable INTEGER
                )
            """)
            conn.commit()
            conn.close()

            conn = sqlite3.connect(str(db_path))
            columns = mod._credential_columns(conn)
            conn.close()

            expected = {"id", "name", "data", "type", "createdAt", "updatedAt",
                        "isManaged", "isGlobal", "isResolvable"}
            assert columns == expected

    def test_handles_usageScope_column(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("""
                CREATE TABLE credentials_entity (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    usageScope TEXT
                )
            """)
            conn.commit()
            conn.close()

            conn = sqlite3.connect(str(db_path))
            columns = mod._credential_columns(conn)
            conn.close()

            assert "usageScope" in columns


@pytest.fixture
def mock_env():
    """Fixture providing a complete mock environment for cmd_sync tests."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        store = tmpdir / "bw"
        store.mkdir()
        n8n_dir = tmpdir / "n8n"
        n8n_dir.mkdir()
        db_path = n8n_dir / "database.sqlite"
        config_path = n8n_dir / "config"

        # Create config with encryption key
        raw_key = base64.b64encode(b"x" * 32).decode()
        config_path.write_text(json.dumps({"encryptionKey": raw_key}))

        # Create index.json
        (store / "index.json").write_text(json.dumps([
            {"file": "supabase.json", "name": "supabase", "n8n_name": "Supabase"},
            {"file": "binance.json", "name": "binance", "n8n_name": "Binance"},
        ]))
        (store / "supabase.json").write_text(json.dumps({
            "value": "supa-secret", "name": "supabase", "n8n_name": "Supabase"
        }))
        (store / "binance.json").write_text(json.dumps({
            "value": "binance-secret", "name": "binance", "n8n_name": "Binance"
        }))
        # Secure permissions
        for f in store.glob("*.json"):
            f.chmod(0o600)

        with patch("n8n_creds_sync.STORE", store), \
             patch("n8n_creds_sync.N8N_DB", db_path), \
             patch("n8n_creds_sync.N8N_CONFIG", config_path):
            yield store, db_path, config_path


class TestCmdSync:
    """Tests for cmd_sync function."""

    def test_check_mode_reports_missing(self, mock_env):
        store, db_path, config_path = mock_env

        # Create DB with full schema but no credentials
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER,
                usageScope TEXT
            )
        """)
        conn.commit()
        conn.close()

        with patch("builtins.print") as mock_print:
            result = mod.cmd_sync(check=True)

        assert result == 1
        mock_print.assert_any_call("  MISSING: Supabase")
        mock_print.assert_any_call("  MISSING: Binance")

    def test_check_mode_reports_present(self, mock_env):
        store, db_path, config_path = mock_env

        # Create DB with existing credentials - need full schema that matches _credential_columns
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER,
                usageScope TEXT
            )
        """)
        conn.execute("INSERT INTO credentials_entity (id, name) VALUES ('id1', 'Supabase')")
        conn.execute("INSERT INTO credentials_entity (id, name) VALUES ('id2', 'Binance')")
        conn.commit()
        conn.close()

        with patch("builtins.print") as mock_print:
            result = mod.cmd_sync(check=True)

        assert result == 0
        mock_print.assert_any_call("check: 2/2 present")

    def test_sync_creates_new_credentials(self, mock_env):
        store, db_path, config_path = mock_env

        # Create DB with full schema
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER,
                usageScope TEXT
            )
        """)
        conn.commit()
        conn.close()

        result = mod.cmd_sync(check=False)

        assert result == 0
        # Verify DB has credentials
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute("SELECT name FROM credentials_entity").fetchall()
        conn.close()
        assert len(rows) == 2
        names = {r[0] for r in rows}
        assert names == {"Supabase", "Binance"}

    def test_sync_deduplicates(self, mock_env):
        store, db_path, config_path = mock_env

        # Create DB with duplicate names
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER
            )
        """)
        conn.execute("INSERT INTO credentials_entity (id, name) VALUES ('id1', 'Supabase')")
        conn.execute("INSERT INTO credentials_entity (id, name) VALUES ('id2', 'Supabase')")
        conn.execute("INSERT INTO credentials_entity (id, name) VALUES ('id3', 'Binance')")
        conn.commit()
        conn.close()

        with patch("builtins.print") as mock_print:
            result = mod.cmd_sync(check=False)

        assert result == 0
        # Should have deduplicated
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute("SELECT id, name FROM credentials_entity").fetchall()
        conn.close()
        assert len(rows) == 2  # deduped from 3 to 2

    def test_sync_force_updates_existing(self, mock_env):
        store, db_path, config_path = mock_env

        # Create DB with existing credential
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER
            )
        """)
        conn.execute("INSERT INTO credentials_entity (id, name, data) VALUES ('existing-id', 'Supabase', 'old-data')")
        conn.commit()
        conn.close()

        result = mod.cmd_sync(check=False, force=True)

        assert result == 0
        # Verify data was updated
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT data FROM credentials_entity WHERE id='existing-id'").fetchone()
        conn.close()
        assert row[0] != "old-data"
        # Should be encrypted JSON
        data = json.loads(row[0])
        assert "name" in data and "value" in data

    def test_sync_skips_usageScope_when_missing(self, mock_env):
        store, db_path, config_path = mock_env

        # Create DB without usageScope column
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER
            )
        """)
        conn.commit()
        conn.close()

        with patch("builtins.print") as mock_print:
            result = mod.cmd_sync(check=False)

        assert result == 0
        mock_print.assert_any_call("DRIFT: skipped ['usageScope'] (absent from this n8n build's table)")

    def test_sync_prunes_orphans(self, mock_env):
        store, db_path, config_path = mock_env

        # Create DB with extra credential not in mirror
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER
            )
        """)
        conn.execute("INSERT INTO credentials_entity (id, name) VALUES ('id1', 'Supabase')")
        conn.execute("INSERT INTO credentials_entity (id, name) VALUES ('id2', 'ExtraCred')")
        conn.commit()
        conn.close()

        with patch("builtins.print") as mock_print:
            result = mod.cmd_sync(check=False, prune=True)

        assert result == 0
        # ExtraCred should be pruned
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute("SELECT name FROM credentials_entity").fetchall()
        conn.close()
        names = {r[0] for r in rows}
        assert "ExtraCred" not in names

    def test_missing_mirror_returns_2(self):
        # Create a temporary path that doesn't exist
        nonexistent = Path("/tmp/nonexistent_creds_store_12345")
        with patch("n8n_creds_sync.STORE", nonexistent), \
             patch("n8n_creds_sync.N8N_DB", Path("/tmp/test.db")), \
             patch("builtins.print") as mock_print:
            result = mod.cmd_sync(check=False)
        assert result == 2
        mock_print.assert_called_once()

    def test_empty_mirror_returns_2(self, mock_env):
        store, db_path, config_path = mock_env
        # Clear index.json
        (store / "index.json").write_text("[]")

        with patch("builtins.print") as mock_print:
            result = mod.cmd_sync(check=False)

        assert result == 2
        mock_print.assert_called_once_with("no secrets in mirror")


class TestMain:
    """Tests for main CLI entry point."""

    @patch("n8n_creds_sync.cmd_list")
    def test_list_flag(self, mock_cmd_list):
        mock_cmd_list.return_value = 0
        with patch.object(sys, "argv", ["n8n_creds_sync.py", "--list"]):
            result = mod.main()
        assert result == 0
        mock_cmd_list.assert_called_once()

    @patch("n8n_creds_sync.cmd_sync")
    def test_check_flag(self, mock_cmd_sync):
        mock_cmd_sync.return_value = 0
        with patch.object(sys, "argv", ["n8n_creds_sync.py", "--check"]):
            result = mod.main()
        assert result == 0
        mock_cmd_sync.assert_called_once_with(True, False, False)

    @patch("n8n_creds_sync.cmd_sync")
    def test_prune_flag(self, mock_cmd_sync):
        mock_cmd_sync.return_value = 0
        with patch.object(sys, "argv", ["n8n_creds_sync.py", "--prune"]):
            result = mod.main()
        assert result == 0
        mock_cmd_sync.assert_called_once_with(False, True, False)

    @patch("n8n_creds_sync.cmd_sync")
    def test_force_flag(self, mock_cmd_sync):
        mock_cmd_sync.return_value = 0
        with patch.object(sys, "argv", ["n8n_creds_sync.py", "--force"]):
            result = mod.main()
        assert result == 0
        mock_cmd_sync.assert_called_once_with(False, False, True)

    @patch("n8n_creds_sync.cmd_sync")
    def test_combined_flags(self, mock_cmd_sync):
        mock_cmd_sync.return_value = 0
        with patch.object(sys, "argv", ["n8n_creds_sync.py", "--check", "--prune", "--force"]):
            result = mod.main()
        assert result == 0
        mock_cmd_sync.assert_called_once_with(True, True, True)

    def test_no_args_defaults_to_sync(self):
        with patch.object(sys, "argv", ["n8n_creds_sync.py"]), \
             patch("n8n_creds_sync.cmd_sync", return_value=0) as mock_sync:
            result = mod.main()
        assert result == 0
        mock_sync.assert_called_once_with(False, False, False)


class TestIntegrationScenarios:
    """Integration-style tests for realistic scenarios."""

    @patch("n8n_creds_sync.N8N_CONFIG")
    @patch("n8n_creds_sync.N8N_DB", new_callable=MagicMock)
    @patch("n8n_creds_sync.STORE")
    @patch("n8n_creds_sync._read_mirror_json")
    def test_full_sync_flow(self, mock_read, mock_store, mock_db, mock_config):
        """Test complete sync from mirror to DB."""
        # Setup mocks
        tmpdir = tempfile.mkdtemp()
        db_path = Path(tmpdir) / "database.sqlite"
        mock_db.__str__.return_value = str(db_path)
        mock_db.__fspath__.return_value = str(db_path)

        raw_key = base64.b64encode(b"x" * 32).decode()
        mock_config.read_text.return_value = json.dumps({"encryptionKey": raw_key})

        mock_store.__truediv__.return_value.exists.return_value = True
        mock_read.side_effect = [
            [{"file": "sec1.json", "name": "kalshi", "n8n_name": "Kalshi Key"}],
            {"value": "private-key-pem", "name": "kalshi", "n8n_name": "Kalshi Key"},
        ]

        # Create empty DB with full schema
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER,
                usageScope TEXT
            )
        """)
        conn.commit()
        conn.close()

        result = mod.cmd_sync(check=False)

        assert result == 0
        # Verify credential created
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT name, type, data FROM credentials_entity").fetchone()
        conn.close()
        assert row[0] == "Kalshi Key"
        assert row[1] == "httpHeaderAuth"
        data = json.loads(row[2])
        # The encrypted data has format: {"name": encrypted_header_name, "value": encrypted_header_value}
        assert "name" in data
        assert "value" in data
        # Both should be encrypted base64 strings
        assert len(data["name"]) > 20
        assert len(data["value"]) > 20

    @patch("n8n_creds_sync.N8N_CONFIG")
    @patch("n8n_creds_sync.N8N_DB", new_callable=MagicMock)
    @patch("n8n_creds_sync.STORE")
    @patch("n8n_creds_sync._read_mirror_json")
    def test_check_mode_dry_run(self, mock_read, mock_store, mock_db, mock_config):
        """Test --check mode makes no changes."""
        tmpdir = tempfile.mkdtemp()
        db_path = Path(tmpdir) / "database.sqlite"
        mock_db.__str__.return_value = str(db_path)
        mock_db.__fspath__.return_value = str(db_path)

        raw_key = base64.b64encode(b"x" * 32).decode()
        mock_config.read_text.return_value = json.dumps({"encryptionKey": raw_key})

        mock_store.__truediv__.return_value.exists.return_value = True
        mock_read.side_effect = [
            [{"file": "sec1.json", "name": "openai", "n8n_name": "OpenAI"}],
            {"value": "sk-test", "name": "openai", "n8n_name": "OpenAI"},
        ]

        # Create DB with NO credentials - full schema
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE credentials_entity (
                id TEXT PRIMARY KEY,
                name TEXT,
                data TEXT,
                type TEXT,
                createdAt TEXT,
                updatedAt TEXT,
                isManaged INTEGER,
                isGlobal INTEGER,
                isResolvable INTEGER,
                usageScope TEXT
            )
        """)
        conn.commit()
        conn.close()

        with patch("builtins.print") as mock_print:
            result = mod.cmd_sync(check=True)

        assert result == 1
        mock_print.assert_any_call("  MISSING: OpenAI")
        # DB should be unchanged
        conn = sqlite3.connect(str(db_path))
        count = conn.execute("SELECT COUNT(*) FROM credentials_entity").fetchone()[0]
        conn.close()
        assert count == 0


class TestEdgeCases:
    """Tests for edge cases and error conditions."""

    def test_encrypt_value_with_special_chars(self):
        key = os.urandom(32)
        plaintext = "key\nwith\ttabs\r\nand\0null"
        encrypted = mod.encrypt_value(plaintext, key)
        # Should not raise
        assert encrypted

    @patch("n8n_creds_sync.N8N_CONFIG")
    def test_load_encryption_key_invalid_base64(self, mock_config):
        mock_config.read_text.return_value = json.dumps({"encryptionKey": "not-base64!"})
        with pytest.raises(Exception):  # binascii.Error
            mod.load_encryption_key()

    @patch("n8n_creds_sync.N8N_CONFIG")
    def test_load_encryption_key_missing_key(self, mock_config):
        mock_config.read_text.return_value = json.dumps({})
        with pytest.raises(KeyError):
            mod.load_encryption_key()

    def test_iso_now_consistency(self):
        """Multiple calls should produce valid timestamps."""
        results = [mod.iso_now() for _ in range(10)]
        for r in results:
            assert r.endswith("Z")
            assert r.count(":") == 2  # HH:MM:SS
            assert "." in r

    def test_header_for_empty_string(self):
        assert mod.header_for("") == mod.DEFAULT_HEADER

    def test_header_for_none_raises(self):
        with pytest.raises(AttributeError):
            mod.header_for(None)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])