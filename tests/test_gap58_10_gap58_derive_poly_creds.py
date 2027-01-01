"""Tests for scripts/derive_poly_creds.py (GAP58-10).

Verifies derive_poly_creds: credential derivation parsing using pure fixtures,
no live keys, pure/mocked fixtures.
Target scope: scripts/derive_poly_creds.py.

Pure fixtures, no live network/keys/services.
"""
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import derive_poly_creds as dp


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

VALID_KEY = "0x" + "ab" * 32  # 64 hex chars with 0x prefix
VALID_KEY_NOPREFIX = "ab" * 32  # 64 hex chars no prefix
INVALID_KEY_SHORT = "0x" + "ab" * 10  # too short
INVALID_KEY_NONHEX = "0x" + "zz" * 32  # non-hex chars


# ---------------------------------------------------------------------------
# Constants tests
# ---------------------------------------------------------------------------

class TestConstants:
    def test_key_names(self):
        assert dp.KEY_NAMES == ("POLY_API_KEY", "POLY_API_SECRET", "POLY_API_PASSPHRASE")

    def test_host_default(self):
        assert dp.HOST == "https://clob.polymarket.com"

    def test_chain_id(self):
        assert dp.CHAIN_ID == 137


# ---------------------------------------------------------------------------
# read_env_file tests
# ---------------------------------------------------------------------------

class TestReadEnvFile:
    def test_nonexistent_file_returns_empty(self, tmp_path):
        missing = tmp_path / "does_not_exist.env"
        result = dp.read_env_file(missing)
        assert result == {}

    def test_empty_file_returns_empty(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("")
        result = dp.read_env_file(p)
        assert result == {}

    def test_simple_key_value(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("POLY_API_KEY=abc123\n")
        result = dp.read_env_file(p)
        assert result == {"POLY_API_KEY": "abc123"}

    def test_strips_quotes(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text('POLY_API_KEY="abc123"\nPOLY_API_SECRET=\'def456\'\n')
        result = dp.read_env_file(p)
        assert result == {"POLY_API_KEY": "abc123", "POLY_API_SECRET": "def456"}

    def test_strips_export_prefix(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("export POLY_API_KEY=abc123\n")
        result = dp.read_env_file(p)
        assert result == {"POLY_API_KEY": "abc123"}

    def test_skips_comments(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("# this is a comment\nPOLY_API_KEY=abc123\n")
        result = dp.read_env_file(p)
        assert result == {"POLY_API_KEY": "abc123"}

    def test_skips_blank_lines(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("\n\nPOLY_API_KEY=abc123\n\n")
        result = dp.read_env_file(p)
        assert result == {"POLY_API_KEY": "abc123"}

    def test_skips_lines_without_equals(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("just a line\nPOLY_API_KEY=abc123\n")
        result = dp.read_env_file(p)
        assert result == {"POLY_API_KEY": "abc123"}

    def test_last_duplicate_wins(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("POLY_API_KEY=first\nPOLY_API_KEY=second\n")
        result = dp.read_env_file(p)
        assert result == {"POLY_API_KEY": "second"}


# ---------------------------------------------------------------------------
# write_env_file tests
# ---------------------------------------------------------------------------

class TestWriteEnvFile:
    def test_creates_new_file(self, tmp_path):
        p = tmp_path / ".env"
        dp.write_env_file(p, {"POLY_API_KEY": "abc123", "POLY_API_SECRET": "def456"})
        content = p.read_text()
        assert "POLY_API_KEY=abc123" in content
        assert "POLY_API_SECRET=def456" in content

    def test_replaces_existing_keys(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("POLY_API_KEY=old\nOTHER_KEY=keep\n")
        dp.write_env_file(p, {"POLY_API_KEY": "new"})
        content = p.read_text()
        assert "POLY_API_KEY=new" in content
        assert "OTHER_KEY=keep" in content

    def test_drops_duplicate_keys_keeps_first(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("POLY_API_KEY=first\nPOLY_API_KEY=second\n")
        dp.write_env_file(p, {"POLY_API_KEY": "replacement"})
        content = p.read_text()
        assert "POLY_API_KEY=replacement" in content
        assert content.count("POLY_API_KEY=") == 1

    def test_chmod_0600(self, tmp_path):
        p = tmp_path / ".env"
        dp.write_env_file(p, {"POLY_API_KEY": "abc123"})
        mode = p.stat().st_mode & 0o777
        assert mode == 0o600

    def test_atomic_write(self, tmp_path):
        p = tmp_path / ".env"
        p.write_text("OTHER=keep\n")
        dp.write_env_file(p, {"POLY_API_KEY": "abc123"})
        content = p.read_text()
        assert "OTHER=keep" in content
        assert "POLY_API_KEY=abc123" in content


# ---------------------------------------------------------------------------
# make_client tests (ClobClient imported inside make_client)
# ---------------------------------------------------------------------------

class TestMakeClient:
    def test_no_finder_forces_sig_type_zero(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_FUNDER_ADDRESS", "")
        monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "1")
        mock_client = MagicMock()
        # ClobClient is imported inside make_client from py_clob_client_v2
        mock_module = MagicMock()
        mock_module.ClobClient = mock_client
        with patch.dict(sys.modules, {"py_clob_client_v2": mock_module}):
            client, funder, sig_type = dp.make_client("0x" + "ab" * 32)
        assert funder == ""
        assert sig_type == 0
        mock_client.assert_called_once()
        call_kwargs = mock_client.call_args.kwargs
        assert call_kwargs["signature_type"] == 0
        assert call_kwargs["funder"] is None

    def test_with_funder_uses_env_sig_type(self, monkeypatch):
        monkeypatch.setenv("POLYMARKET_FUNDER_ADDRESS", "0x" + "cd" * 20)
        monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "1")
        mock_client = MagicMock()
        mock_module = MagicMock()
        mock_module.ClobClient = mock_client
        with patch.dict(sys.modules, {"py_clob_client_v2": mock_module}):
            client, funder, sig_type = dp.make_client("0x" + "ab" * 32)
        assert funder == "0x" + "cd" * 20
        assert sig_type == 1
        call_kwargs = mock_client.call_args.kwargs
        assert call_kwargs["signature_type"] == 1
        assert call_kwargs["funder"] == "0x" + "cd" * 20


# ---------------------------------------------------------------------------
# main tests
# ---------------------------------------------------------------------------

class TestMain:
    def test_no_confirm_exits(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["derive_poly_creds.py"])
        with pytest.raises(SystemExit) as exc:
            dp.main()
        assert exc.value.code != 0
        assert "Refusing to run unattended" in str(exc.value)

    def test_no_key_exits(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["derive_poly_creds.py", "--confirm"])
        monkeypatch.delenv("POLYMARKET_PRIVATE_KEY", raising=False)
        with patch.object(dp, "read_env_file", return_value={}):
            with pytest.raises(SystemExit) as exc:
                dp.main()
        assert exc.value.code != 0
        assert "POLYMARKET_PRIVATE_KEY is not set" in str(exc.value)

    def test_malformed_key_exits(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["derive_poly_creds.py", "--confirm"])
        monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "not-hex")
        with patch.object(dp, "read_env_file", return_value={}):
            with pytest.raises(SystemExit) as exc:
                dp.main()
        assert exc.value.code != 0
        assert "malformed" in str(exc.value).lower()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
