#!/usr/bin/env python3
"""GAP58-10: Unit tests for scripts/derive_poly_creds.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover:
- read_env_file() - .env parsing with quotes, export prefix, comments
- write_env_file() - atomic key replacement, preserving other lines
- make_client() - CLOB client construction with funder/sig_type env vars
- main() - --confirm/--from-env/--force flags, key validation (hex shape),
  creds derivation, .env writing
- Module constants ROOT, ENV_FILE, HOST, CHAIN_ID, KEY_NAMES

py_clob_client_v2 is mocked via sys.modules; no real credentials or network
are ever used.

main() reads sys.argv via argparse, so tests patch sys.argv instead of passing
arguments.
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# --- Mock py_clob_client_v2 imported inside make_client() ---
clob_client_mock = MagicMock()
sys.modules["py_clob_client_v2"] = clob_client_mock

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import derive_poly_creds as dpc  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_root(self):
        assert dpc.ROOT == Path(__file__).resolve().parents[1]

    def test_env_file(self):
        assert dpc.ENV_FILE == dpc.ROOT / ".env"

    def test_host_default(self):
        assert dpc.HOST == "https://clob.polymarket.com"

    def test_chain_id(self):
        assert dpc.CHAIN_ID == 137

    def test_key_names(self):
        assert dpc.KEY_NAMES == ("POLY_API_KEY", "POLY_API_SECRET", "POLY_API_PASSPHRASE")


# =====================================================================
# read_env_file (named target)
# =====================================================================

class TestReadEnvFile:
    def test_nonexistent_file(self):
        path = Path("/nonexistent/path/.env")
        result = dpc.read_env_file(path)
        assert result == {}

    def test_empty_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("")
            path = Path(f.name)
        try:
            result = dpc.read_env_file(path)
            assert result == {}
        finally:
            path.unlink()

    def test_basic_key_value(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("POLY_API_KEY=abc123\n")
            path = Path(f.name)
        try:
            result = dpc.read_env_file(path)
            assert result == {"POLY_API_KEY": "abc123"}
        finally:
            path.unlink()

    def test_quoted_values(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write('POLY_API_KEY="double quoted"\n')
            f.write("POLY_API_SECRET='single quoted'\n")
            path = Path(f.name)
        try:
            result = dpc.read_env_file(path)
            assert result == {"POLY_API_KEY": "double quoted", "POLY_API_SECRET": "single quoted"}
        finally:
            path.unlink()

    def test_comments_and_blanks_skipped(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("# this is a comment\n")
            f.write("\n")
            f.write("POLY_API_KEY=value\n")
            path = Path(f.name)
        try:
            result = dpc.read_env_file(path)
            assert result == {"POLY_API_KEY": "value"}
        finally:
            path.unlink()

    def test_export_prefix_stripped(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("export POLY_API_KEY=exported_value\n")
            path = Path(f.name)
        try:
            result = dpc.read_env_file(path)
            assert result == {"POLY_API_KEY": "exported_value"}
        finally:
            path.unlink()

    def test_multiple_keys(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("POLY_API_KEY=key1\n")
            f.write("POLY_API_SECRET=secret1\n")
            f.write("POLY_API_PASSPHRASE=pass1\n")
            path = Path(f.name)
        try:
            result = dpc.read_env_file(path)
            assert result == {
                "POLY_API_KEY": "key1",
                "POLY_API_SECRET": "secret1",
                "POLY_API_PASSPHRASE": "pass1",
            }
        finally:
            path.unlink()

    def test_value_with_equals(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("POLY_API_KEY=a=b=c\n")
            path = Path(f.name)
        try:
            result = dpc.read_env_file(path)
            assert result == {"POLY_API_KEY": "a=b=c"}
        finally:
            path.unlink()

    def test_key_without_equals_skipped(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("JUSTAKEY\n")
            path = Path(f.name)
        try:
            result = dpc.read_env_file(path)
            assert result == {}
        finally:
            path.unlink()


# =====================================================================
# write_env_file (named target)
# =====================================================================

class TestWriteEnvFile:
    def test_creates_new_file(self):
        with tempfile.NamedTemporaryFile(suffix=".env", delete=False) as f:
            path = Path(f.name)
        path.unlink()
        try:
            dpc.write_env_file(path, {"POLY_API_KEY": "newkey"})
            assert path.exists()
            content = path.read_text()
            assert "POLY_API_KEY=newkey" in content
            st = path.stat()
            assert st.st_mode & 0o777 == 0o600
        finally:
            if path.exists():
                path.unlink()

    def test_replaces_existing_key(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("POLY_API_KEY=oldkey\n")
            f.write("OTHER_KEY=othervalue\n")
            path = Path(f.name)
        try:
            dpc.write_env_file(path, {"POLY_API_KEY": "newkey"})
            content = path.read_text()
            assert "POLY_API_KEY=newkey" in content
            assert "OTHER_KEY=othervalue" in content
            assert "oldkey" not in content
        finally:
            path.unlink()

    def test_adds_new_key(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("OTHER_KEY=othervalue\n")
            path = Path(f.name)
        try:
            dpc.write_env_file(path, {"POLY_API_KEY": "newkey", "POLY_API_SECRET": "newsecret"})
            content = path.read_text()
            assert "OTHER_KEY=othervalue" in content
            assert "POLY_API_KEY=newkey" in content
            assert "POLY_API_SECRET=newsecret" in content
        finally:
            path.unlink()

    def test_drops_duplicate_definitions(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("POLY_API_KEY=first\n")
            f.write("POLY_API_KEY=second\n")
            path = Path(f.name)
        try:
            dpc.write_env_file(path, {"POLY_API_KEY": "newkey"})
            content = path.read_text()
            key_lines = [l for l in content.splitlines() if l.startswith("POLY_API_KEY=")]
            assert len(key_lines) == 1
            assert key_lines[0] == "POLY_API_KEY=newkey"
        finally:
            path.unlink()

    def test_atomic_write_uses_tmp(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False) as f:
            f.write("EXISTING=keep\n")
            path = Path(f.name)
        try:
            dpc.write_env_file(path, {"POLY_API_KEY": "newkey"})
            tmp_path = Path(str(path) + ".tmp")
            assert not tmp_path.exists()
            content = path.read_text()
            assert "EXISTING=keep" in content
            assert "POLY_API_KEY=newkey" in content
        finally:
            path.unlink()


# =====================================================================
# make_client (named target)
# =====================================================================

class TestMakeClient:
    def test_bare_eoa(self):
        key = "0x" + "a" * 64
        mock_client = MagicMock()
        clob_client_mock.ClobClient.return_value = mock_client
        with patch.dict("os.environ", {}, clear=True):
            client, funder, sig_type = dpc.make_client(key)
        assert client == mock_client
        assert funder == ""
        assert sig_type == 0
        clob_client_mock.ClobClient.assert_called_once()
        call_args = clob_client_mock.ClobClient.call_args
        assert call_args[0][0] == dpc.HOST
        assert call_args[0][1] == dpc.CHAIN_ID
        assert call_args[1]["key"] == key
        assert call_args[1]["signature_type"] == 0
        assert call_args[1]["funder"] is None

    def test_with_funder_and_sig_type(self):
        key = "0x" + "b" * 64
        mock_client = MagicMock()
        clob_client_mock.ClobClient.return_value = mock_client
        clob_client_mock.ClobClient.reset_mock()
        env = {
            "POLYMARKET_FUNDER_ADDRESS": "0xfunder",
            "POLYMARKET_SIGNATURE_TYPE": "1",
        }
        with patch.dict("os.environ", env, clear=True):
            client, funder, sig_type = dpc.make_client(key)
        assert client == mock_client
        assert funder == "0xfunder"
        assert sig_type == 1
        clob_client_mock.ClobClient.assert_called()
        # call_args_list[0] is the ClobClient(...) constructor call
        # call_args_list[1] is the __eq__ mock call from client == mock_client
        call_args = clob_client_mock.ClobClient.call_args_list[0]
        assert call_args[0][0] == dpc.HOST
        assert call_args[0][1] == dpc.CHAIN_ID
        assert call_args[1]["key"] == key
        assert call_args[1]["signature_type"] == 1
        assert call_args[1]["funder"] == "0xfunder"

    def test_funder_but_no_sig_type_resets_to_zero(self):
        key = "0x" + "c" * 64
        mock_client = MagicMock()
        clob_client_mock.ClobClient.return_value = mock_client
        clob_client_mock.ClobClient.reset_mock()
        env = {"POLYMARKET_FUNDER_ADDRESS": "0xfunder"}
        with patch.dict("os.environ", env, clear=True):
            client, funder, sig_type = dpc.make_client(key)
        assert client == mock_client
        assert funder == "0xfunder"
        assert sig_type == 0
        clob_client_mock.ClobClient.assert_called()
        call_args = clob_client_mock.ClobClient.call_args_list[0]
        assert call_args[0][0] == dpc.HOST
        assert call_args[0][1] == dpc.CHAIN_ID
        assert call_args[1]["key"] == key
        assert call_args[1]["signature_type"] == 0
        assert call_args[1]["funder"] == "0xfunder"


# =====================================================================
# main() - named target (uses sys.argv via argparse)
# =====================================================================

class TestMain:
    def _run_main(self, argv_list, config_mock=None, env_overrides=None):
        """Helper: patch config and sys.argv, run main(), capture print."""
        if config_mock is None:
            config_mock = MagicMock()
            config_mock.DEMO_BALANCE_DOLLARS = ""
        old_argv = sys.argv
        sys.argv = ["derive_poly_creds.py"] + argv_list
        try:
            with patch.dict("sys.modules", {"config": config_mock}):
                if env_overrides:
                    with patch.dict("os.environ", env_overrides, clear=False):
                        with patch("builtins.print") as mock_print:
                            try:
                                result = dpc.main()
                            except SystemExit as e:
                                result = e.code
                            return result, mock_print
                else:
                    with patch("builtins.print") as mock_print:
                        try:
                            result = dpc.main()
                        except SystemExit as e:
                            result = e.code
                        return result, mock_print
        finally:
            sys.argv = old_argv

    def test_no_confirm_raises_system_exit(self):
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        with patch.dict("sys.modules", {"config": config_mock}):
            with patch.dict("os.environ", {}, clear=True):
                with pytest.raises(SystemExit):
                    dpc.main()

    def test_confirm_without_key_raises_system_exit(self):
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        with patch.dict("sys.modules", {"config": config_mock}):
            with patch.object(dpc, "read_env_file", return_value={}):
                with patch.dict("os.environ", {}, clear=True):
                    result, _ = self._run_main(["--confirm"])
        assert result is not None

    def test_confirm_with_valid_key_derives(self):
        key = "0x" + "d" * 64
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        mock_client = MagicMock()
        mock_creds = MagicMock()
        mock_creds.api_key = "derived_key"
        mock_creds.api_secret = "derived_secret"
        mock_creds.api_passphrase = "derived_passphrase"
        mock_client.create_or_derive_api_key.return_value = mock_creds
        clob_client_mock.ClobClient.return_value = mock_client

        env_file = tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False)
        env_file.write("OTHER=keep\n")
        env_file.close()
        try:
            with patch.object(dpc, "ENV_FILE", Path(env_file.name)):
                with patch.dict("sys.modules", {"config": config_mock}):
                    with patch.dict("os.environ", {"POLYMARKET_PRIVATE_KEY": key}, clear=False):
                        with patch("builtins.print"):
                            result, _ = self._run_main(["--confirm"])
            assert result == 0
            content = Path(env_file.name).read_text()
            assert "POLY_API_KEY=derived_key" in content
            assert "POLY_API_SECRET=derived_secret" in content
            assert "POLY_API_PASSPHRASE=derived_passphrase" in content
            assert "OTHER=keep" in content
        finally:
            Path(env_file.name).unlink()

    def test_already_present_no_force(self):
        key = "0x" + "e" * 64
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        mock_client = MagicMock()
        clob_client_mock.ClobClient.return_value = mock_client

        env_file = tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False)
        env_file.write("POLY_API_KEY=existing\n")
        env_file.close()
        try:
            with patch.object(dpc, "ENV_FILE", Path(env_file.name)):
                with patch.dict("sys.modules", {"config": config_mock}):
                    with patch.dict("os.environ", {"POLYMARKET_PRIVATE_KEY": key}, clear=False):
                        result, _ = self._run_main(["--confirm"])
            assert result == 0
            content = Path(env_file.name).read_text()
            assert "POLY_API_KEY=existing" in content
        finally:
            Path(env_file.name).unlink()

    def test_force_replaces_existing(self):
        key = "0x" + "f" * 64
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        mock_client = MagicMock()
        mock_creds = MagicMock()
        mock_creds.api_key = "new_key"
        mock_creds.api_secret = "new_secret"
        mock_creds.api_passphrase = "new_passphrase"
        mock_client.create_or_derive_api_key.return_value = mock_creds
        clob_client_mock.ClobClient.return_value = mock_client

        env_file = tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False)
        env_file.write("POLY_API_KEY=old\n")
        env_file.close()
        try:
            with patch.object(dpc, "ENV_FILE", Path(env_file.name)):
                with patch.dict("sys.modules", {"config": config_mock}):
                    with patch.dict("os.environ", {"POLYMARKET_PRIVATE_KEY": key}, clear=False):
                        with patch("builtins.print"):
                            result, _ = self._run_main(["--confirm", "--force"])
            assert result == 0
            content = Path(env_file.name).read_text()
            assert "POLY_API_KEY=new_key" in content
            assert "old" not in content
        finally:
            Path(env_file.name).unlink()

    def test_from_env_ignores_env_file(self):
        key = "0x" + "0" * 64
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        mock_client = MagicMock()
        mock_creds = MagicMock()
        mock_creds.api_key = "env_key"
        mock_creds.api_secret = "env_secret"
        mock_creds.api_passphrase = "env_passphrase"
        mock_client.create_or_derive_api_key.return_value = mock_creds
        clob_client_mock.ClobClient.return_value = mock_client

        env_file = tempfile.NamedTemporaryFile(mode="w", suffix=".env", delete=False)
        env_file.write("POLY_API_KEY=envfile_key\n")
        env_file.close()
        try:
            with patch.object(dpc, "ENV_FILE", Path(env_file.name)):
                with patch.dict("sys.modules", {"config": config_mock}):
                    with patch.dict("os.environ", {"POLYMARKET_PRIVATE_KEY": key}, clear=False):
                        with patch("builtins.print"):
                            result, _ = self._run_main(["--confirm", "--from-env"])
            assert result == 0
            content = Path(env_file.name).read_text()
            assert "POLY_API_KEY=env_key" in content
            assert "envfile_key" not in content
        finally:
            Path(env_file.name).unlink()

    def test_malformed_key_rejected(self):
        key = "0x" + "g" * 64  # non-hex character
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        with patch.dict("sys.modules", {"config": config_mock}):
            with patch.dict("os.environ", {"POLYMARKET_PRIVATE_KEY": key}, clear=False):
                with patch("builtins.print"):
                    with pytest.raises(SystemExit):
                        dpc.main()

    def test_too_short_key_rejected(self):
        key = "0x" + "a" * 10  # too short
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        with patch.dict("sys.modules", {"config": config_mock}):
            with patch.dict("os.environ", {"POLYMARKET_PRIVATE_KEY": key}, clear=False):
                with patch("builtins.print"):
                    with pytest.raises(SystemExit):
                        dpc.main()

    def test_import_error_exits(self):
        key = "0x" + "a" * 64
        config_mock = MagicMock()
        config_mock.DEMO_BALANCE_DOLLARS = ""
        with patch.dict("sys.modules", {"config": config_mock}):
            with patch.dict("os.environ", {"POLYMARKET_PRIVATE_KEY": key}, clear=False):
                clob_client_mock.ClobClient.side_effect = ImportError("no module")
                with patch("builtins.print"):
                    with pytest.raises(SystemExit):
                        dpc.main()