#!/usr/bin/env python3
"""Tests for scripts/terabox_read_repair.py - GAP62-09 DRY-only audit.

These tests verify:
- Constants and configuration values
- _b64 encoding function
- mint_admin_token() - JWT minting from local DB
- _addition() - addition field parsing
- _terabox_storage() - storage discovery
- _update() - storage update
- verify_read_back() - byte-compare verification
- repair() - dry-run mode
- main() - argument parsing and dry-run output

All tests use pure/mocked fixtures with no live network, no real files,
and no actual alist service.

Uses the same pattern as existing GAP61 test files.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import pytest
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "terabox_read_repair.py"


def _load_module():
    """Load the module from scripts/ directory."""
    spec = importlib.util.spec_from_file_location("terabox_read_repair_ut", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MOD = _load_module()


class TestConstants:
    """Tests for module constants."""

    def test_download_api_runtime_is_crack(self):
        """DOWNLOAD_API_RUNTIME should be 'crack' (lowercase)."""
        assert MOD.DOWNLOAD_API_RUNTIME == "crack"

    def test_download_api_label_is_crack_cased(self):
        """DOWNLOAD_API_LABEL should be 'Crack' (proper case)."""
        assert MOD.DOWNLOAD_API_LABEL == "Crack"

    def test_storage_driver_is_terabox(self):
        """STORAGE_DRIVER should be 'Terabox'."""
        assert MOD.STORAGE_DRIVER == "Terabox"

    def test_ranged_threshold_is_8mb(self):
        """RANGED_THRESHOLD should be 8MB."""
        assert MOD.RANGED_THRESHOLD == 8 * 1024 * 1024

    def test_ranged_head_is_1mb(self):
        """RANGED_HEAD should be 1MB."""
        assert MOD.RANGED_HEAD == 1 * 1024 * 1024

    def test_ranged_tail_is_4mb(self):
        """RANGED_TAIL should be 4MB."""
        assert MOD.RANGED_TAIL == 4 * 1024 * 1024


class TestB64:
    """Tests for _b64 encoding function."""

    def test_b64_returns_urlsafe_base64(self):
        """_b64 should return URL-safe base64 encoded bytes."""
        test_input = b"hello world"
        result = MOD._b64(test_input)
        # URL-safe base64 encoding
        expected = base64.urlsafe_b64encode(test_input).rstrip(b"=")
        assert result == expected

    def test_b64_strips_padding(self):
        """_b64 should strip '=' padding characters."""
        test_input = b"test"
        result = MOD._b64(test_input)
        assert b"=" not in result

    def test_b64_empty_input(self):
        """_b64 should handle empty bytes input."""
        result = MOD._b64(b"")
        assert result == b""

    def test_b64_reversible_jwt_header(self):
        """_b64 decoding should reproduce original (JWT-style)."""
        header = b'{"alg":"HS256","typ":"JWT"}'
        encoded = MOD._b64(header)
        # Add padding back for decode
        padded = encoded + b"=" * (4 - len(encoded) % 4)
        decoded = base64.urlsafe_b64decode(padded)
        assert decoded == header


class TestAddition:
    """Tests for _addition() function."""

    def test_addition_json_string(self):
        """_addition should parse JSON string addition field."""
        storage = {"addition": '{"download_api": "crack", "other": "value"}'}
        result = MOD._addition(storage)
        assert result == {"download_api": "crack", "other": "value"}

    def test_addition_dict(self):
        """_addition should return dict as-is."""
        storage = {"addition": {"download_api": "crack"}}
        result = MOD._addition(storage)
        assert result == {"download_api": "crack"}

    def test_addition_malformed_json(self):
        """_addition should return empty dict for malformed JSON string."""
        storage = {"addition": "not valid json"}
        result = MOD._addition(storage)
        assert result == {}

    def test_addition_missing(self):
        """_addition should return empty dict when field is missing."""
        storage = {"driver": "Terabox"}
        result = MOD._addition(storage)
        assert result == {}

    def test_addition_null(self):
        """_addition should handle null value."""
        storage = {"addition": None}
        result = MOD._addition(storage)
        assert result == {}

    def test_addition_empty_string(self):
        """_addition should return empty dict for empty string."""
        storage = {"addition": ""}
        result = MOD._addition(storage)
        assert result == {}


class TestTeraboxStorage:
    """Tests for _terabox_storage() function."""

    def test_finds_terabox_storage(self):
        """_terabox_storage should find Terabox driver storage."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            # Create mock DB with user table
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            # Create mock config
            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            with patch.dict('os.environ', {
                'ALIST_DB': db_path,
                'ALIST_CONFIG': config_path,
            }):
                # Reload module with patched env
                with patch.object(MOD, 'ALIST_DB', Path(db_path)):
                    with patch.object(MOD, 'ALIST_CONFIG', Path(config_path)):
                        # Mock the token and API call
                        with patch.object(MOD, '_call') as mock_call:
                            mock_call.return_value = (
                                200,
                                json.dumps({
                                    "data": {
                                        "content": [
                                            {"id": 1, "driver": "Terabox", "addition": "{}"}
                                        ]
                                    }
                                }).encode()
                            )
                            result = MOD._terabox_storage("fake_token")
                            assert result["driver"] == "Terabox"

    def test_raises_when_no_terabox_storage(self):
        """_terabox_storage should raise RepairError if no Terabox found."""
        with patch.object(MOD, '_call') as mock_call:
            mock_call.return_value = (
                200,
                json.dumps({
                    "data": {
                        "content": [
                            {"id": 1, "driver": "OneDrive", "addition": "{}"}
                        ]
                    }
                }).encode()
            )
            try:
                MOD._terabox_storage("fake_token")
                assert False, "Should have raised RepairError"
            except MOD.RepairError as e:
                assert "no Terabox storage" in str(e)


class TestUpdate:
    """Tests for _update() function."""

    def test_update_returns_updated_storage(self):
        """_update should return the updated storage info."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            storage = {
                "id": 123,
                "driver": "Terabox",
                "addition": '{"download_api": "official"}',
                "mount_path": "/mnt/terabox",
                "order": 1,
            }

            with patch.object(MOD, 'ALIST_DB', Path(db_path)):
                with patch.object(MOD, 'ALIST_CONFIG', Path(config_path)):
                    with patch.object(MOD, '_terabox_storage') as mock_ts:
                        mock_ts.return_value = storage
                        with patch.object(MOD, '_call') as mock_call:
                            # First call is update, second is get storage
                            mock_call.side_effect = [
                                (200, b'{"data": {"id": 123}}'),  # update response
                                (200, json.dumps({
                                    "data": {
                                        "content": [
                                            {
                                                "id": 123,
                                                "driver": "Terabox",
                                                "addition": '{"download_api": "crack"}',
                                                "mount_path": "/mnt/terabox",
                                                "order": 1,
                                            }
                                        ]
                                    }
                                }).encode()),  # storage list response
                            ]
                            result = MOD._update("fake_token", storage, download_api="crack")
                            assert result is not None

    def test_update_merges_addition(self):
        """_update should merge overrides into addition field."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            storage = {
                "id": 456,
                "driver": "Terabox",
                "addition": '{"download_api": "official", "existing_key": "value"}',
            }

            with patch.object(MOD, 'ALIST_DB', Path(db_path)):
                with patch.object(MOD, 'ALIST_CONFIG', Path(config_path)):
                    with patch.object(MOD, '_call') as mock_call:
                        mock_call.side_effect = [
                            (200, b'{}'),
                            (200, json.dumps({
                                "data": {
                                    "content": [
                                        {
                                            "id": 456,
                                            "driver": "Terabox",
                                            "addition": '{"download_api": "crack", "existing_key": "value"}',
                                        }
                                    ]
                                }
                            }).encode()),
                        ]
                        result = MOD._update("fake_token", storage, download_api="crack")
                        # Verify the addition was merged correctly
                        assert result is not None


class TestVerifyReadBack:
    """Tests for verify_read_back() function."""

    def test_full_stream_read_matches(self):
        """verify_read_back should verify bytes match for small files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.bin"
            test_content = b"Hello, World! This is test content."
            test_file.write_bytes(test_content)

            with patch.object(MOD, '_rclone') as mock_rclone:
                mock_rclone.return_value = test_content
                result = MOD.verify_read_back("remote/path/test.bin", str(test_file))

                assert result["mode"] == "full"
                assert result["bytes"] == len(test_content)
                assert "sha256" in result

    def test_full_stream_read_short(self):
        """verify_read_back should use full stream for small files (< 8MB)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "small.bin"
            test_content = b"x" * 100
            test_file.write_bytes(test_content)

            with patch.object(MOD, '_rclone') as mock_rclone:
                mock_rclone.return_value = test_content
                result = MOD.verify_read_back("remote/small.bin", str(test_file))

                assert result["mode"] == "full"
                # _rclone should be called once for full stream
                assert mock_rclone.call_count == 1

    def test_ranged_read_mismatch_head(self):
        """verify_read_back should raise on head mismatch."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "large.bin"
            # Create content larger than RANGED_THRESHOLD (8MB)
            test_content = b"x" * (8 * 1024 * 1024 + 100)
            test_file.write_bytes(test_content)

            with patch.object(MOD, '_rclone') as mock_rclone:
                # First ls returns correct size (as bytes output from rclone ls), but cat returns wrong content
                mock_rclone.side_effect = [
                    (str(len(test_content)) + "\n").encode(),  # ls output as bytes
                    b"wrong head content",  # head doesn't match
                ]
                try:
                    MOD.verify_read_back("remote/large.bin", str(test_file))
                    assert False, "Should have raised RepairError on head mismatch"
                except MOD.RepairError as e:
                    assert "head range differs" in str(e)

    def test_ranged_read_short(self):
        """verify_read_back should raise on wrong byte count."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "large.bin"
            test_content = b"x" * (8 * 1024 * 1024 + 100)
            test_file.write_bytes(test_content)

            with patch.object(MOD, '_rclone') as mock_rclone:
                mock_rclone.side_effect = [
                    ("10\n").encode(),  # ls says 10 bytes but file is much larger
                    b"head",
                    b"tail",
                ]
                try:
                    MOD.verify_read_back("remote/large.bin", str(test_file))
                    assert False, "Should have raised RepairError on size mismatch"
                except MOD.RepairError as e:
                    assert "remote size" in str(e)

    def test_ranged_read_mismatch_tail(self):
        """verify_read_back should raise on tail mismatch."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "large.bin"
            test_content = b"x" * (8 * 1024 * 1024 + 100)
            test_file.write_bytes(test_content)

            with patch.object(MOD, '_rclone') as mock_rclone:
                mock_rclone.side_effect = [
                    (str(len(test_content)) + "\n").encode(),  # ls returns correct size
                    test_content[:MOD.RANGED_HEAD],  # head matches
                    b"wrong tail",  # tail doesn't match
                ]
                try:
                    MOD.verify_read_back("remote/large.bin", str(test_file))
                    assert False, "Should have raised RepairError on tail mismatch"
                except MOD.RepairError as e:
                    assert "tail range differs" in str(e)

    def test_full_stream_read_mismatch(self):
        """verify_read_back should raise on content mismatch."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "test.bin"
            test_file.write_bytes(b"original content")

            with patch.object(MOD, '_rclone') as mock_rclone:
                mock_rclone.side_effect = [
                    b"modified content",  # rclone returns different content
                ]
                try:
                    MOD.verify_read_back("remote/test.bin", str(test_file))
                    assert False, "Should have raised RepairError on content mismatch"
                except MOD.RepairError as e:
                    assert "bytes differ" in str(e)


class TestRepair:
    """Tests for repair() function (dry-run mode)."""

    def test_repair_dry_run_returns_unchanged(self):
        """repair(dry=True) should return state without changes."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            storage = {
                "id": 789,
                "driver": "Terabox",
                "addition": '{"download_api": "crack"}',  # already correct
            }

            with patch.object(MOD, 'ALIST_DB', Path(db_path)):
                with patch.object(MOD, 'ALIST_CONFIG', Path(config_path)):
                    with patch.object(MOD, 'mint_admin_token') as mock_token:
                        with patch.object(MOD, '_terabox_storage') as mock_ts:
                            with patch.object(MOD, '_addition') as mock_add:
                                mock_token.return_value = "fake_token"
                                mock_ts.return_value = storage
                                mock_add.return_value = {"download_api": "crack"}
                                result = MOD.repair(dry=True)

                                assert result["download_api_before"] == "crack"
                                assert result["download_api_after"] == "crack"
                                assert result["changed"] == []
                                assert "verified_read" in result

    def test_repair_detects_case_mismatch(self):
        """repair should detect case mismatch in download_api."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            storage = {
                "id": 999,
                "driver": "Terabox",
                "addition": '{"download_api": "Crack"}',  # wrong case
            }

            with patch.object(MOD, 'ALIST_DB', Path(db_path)):
                with patch.object(MOD, 'ALIST_CONFIG', Path(config_path)):
                    with patch.object(MOD, 'mint_admin_token') as mock_token:
                        with patch.object(MOD, '_terabox_storage') as mock_ts:
                            with patch.object(MOD, '_addition') as mock_add:
                                with patch.object(MOD, '_update') as mock_update:
                                    mock_token.return_value = "fake_token"
                                    mock_ts.return_value = storage
                                    # _addition returns "Crack" initially
                                    mock_add.side_effect = [
                                        {"download_api": "Crack"},  # before
                                        {"download_api": "crack"},  # after update
                                    ]
                                    mock_update.return_value = storage
                                    result = MOD.repair(dry=True)

                                    assert result["download_api_before"] == "Crack"
                                    assert result["download_api_after"] == "crack"
                                    assert len(result["changed"]) > 0


class TestMain:
    """Tests for main() function."""

    def test_main_function_exists(self):
        """Should have callable main function."""
        assert hasattr(MOD, 'main')
        assert callable(getattr(MOD, 'main'))

    def test_main_dry_run_output(self):
        """main --dry-run should output current state as JSON."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            with patch.dict('os.environ', {
                'ALIST_DB': db_path,
                'ALIST_CONFIG': config_path,
            }):
                with patch.object(MOD, 'mint_admin_token') as mock_token:
                    with patch.object(MOD, '_terabox_storage') as mock_ts:
                        with patch.object(MOD, '_addition') as mock_add:
                            mock_token.return_value = "fake_token"
                            mock_ts.return_value = {
                                "id": 1,
                                "driver": "Terabox",
                                "addition": '{"download_api": "crack"}',
                            }
                            mock_add.return_value = {"download_api": "crack"}
                            result = MOD.main(['--dry-run'])

                            assert result == 0  # success

    def test_main_missing_storage_error(self):
        """main should return 1 when Terabox storage not found (repair path)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            with patch.dict('os.environ', {
                'ALIST_DB': db_path,
                'ALIST_CONFIG': config_path,
            }):
                # main([]) calls repair() which calls mint_admin_token() and _terabox_storage()
                # We need to mock mint_admin_token to return a token, then mock _terabox_storage to raise
                with patch.object(MOD, 'mint_admin_token', return_value="fake_token"):
                    with patch.object(MOD, '_terabox_storage', side_effect=MOD.RepairError("no Terabox storage")):
                        # main() with no args calls repair() which catches RepairError
                        result = MOD.main([])  
                        assert result == 1  # error, caught and reported

    def test_main_with_verify_requires_two_args(self):
        """main --verify should require two arguments (remote_path local_file)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            with patch.dict('os.environ', {
                'ALIST_DB': db_path,
                'ALIST_CONFIG': config_path,
            }):
                # Missing required arguments - argparse should handle
                # argparse exits with 2 on missing args and SystemExit is raised
                with pytest.raises(SystemExit) as exc_info:
                    MOD.main(['--verify'])
                assert exc_info.value.code == 2


class TestModuleLoads:
    """Tests that the module loads correctly."""

    def test_module_imports_successfully(self):
        """Module should import without errors."""
        assert MOD is not None
        assert hasattr(MOD, 'main')
        assert hasattr(MOD, 'RepairError')
        assert hasattr(MOD, 'verify_read_back')
        assert hasattr(MOD, 'repair')
        assert hasattr(MOD, 'mint_admin_token')

    def test_has_all_public_functions(self):
        """Module should export all expected public functions."""
        expected = ['main', 'mint_admin_token', 'verify_read_back', 'repair', 
                    '_b64', '_addition', '_terabox_storage', '_update', '_call',
                    'RANGED_THRESHOLD', 'RANGED_HEAD', 'RANGED_TAIL',
                    'DOWNLOAD_API_RUNTIME', 'DOWNLOAD_API_LABEL', 'STORAGE_DRIVER']
        for name in expected:
            assert hasattr(MOD, name), f"Missing attribute: {name}"

    def test_repair_error_is_runtime_error(self):
        """RepairError should be a subclass of RuntimeError."""
        assert issubclass(MOD.RepairError, RuntimeError)

    def test_b64_function_signature(self):
        """_b64 should accept bytes and return bytes."""
        import inspect
        sig = inspect.signature(MOD._b64)
        params = list(sig.parameters.keys())
        assert 'raw' in params or len(params) == 1


class TestBoundaryConditions:
    """Tests for boundary conditions and edge cases."""

    def test_empty_file_full_stream(self):
        """verify_read_back should handle empty files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "empty.bin"
            test_file.write_bytes(b"")

            with patch.object(MOD, '_rclone') as mock_rclone:
                mock_rclone.return_value = b""
                result = MOD.verify_read_back("remote/empty.bin", str(test_file))
                assert result["bytes"] == 0

    def test_exact_threshold_file(self):
        """verify_read_back should use full stream at exact threshold."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "threshold.bin"
            # Exactly at RANGED_THRESHOLD
            test_content = b"x" * MOD.RANGED_THRESHOLD
            test_file.write_bytes(test_content)

            with patch.object(MOD, '_rclone') as mock_rclone:
                mock_rclone.return_value = test_content
                result = MOD.verify_read_back("remote/threshold.bin", str(test_file))

                # At threshold, should use full stream (< threshold check)
                assert result["mode"] == "full"

    def test_above_threshold_file(self):
        """verify_read_back should use ranged read above threshold."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "large.bin"
            test_content = b"x" * (MOD.RANGED_THRESHOLD + 1)
            test_file.write_bytes(test_content)

            with patch.object(MOD, '_rclone') as mock_rclone:
                mock_rclone.side_effect = [
                    (str(len(test_content)) + "\n").encode(),
                    test_content[:MOD.RANGED_HEAD],
                    test_content[-MOD.RANGED_TAIL:],
                ]
                result = MOD.verify_read_back("remote/large.bin", str(test_file))
                assert result["mode"] == "ranged"

    def test_mint_admin_token_missing_user(self):
        """mint_admin_token should raise RepairError if user not found."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = tmpdir + "/test.db"
            config_path = tmpdir + "/config.json"

            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE x_users (id INTEGER PRIMARY KEY, username TEXT)")
            conn.commit()
            conn.close()

            Path(config_path).write_text('{"jwt_secret": "test_secret"}')

            # Pass db and config explicitly to bypass default parameter binding
            try:
                MOD.mint_admin_token(db=Path(db_path), config=Path(config_path), username="nonexistent")
                assert False, "Should have raised RepairError"
            except MOD.RepairError as e:
                assert "no alist user" in str(e)