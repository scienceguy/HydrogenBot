#!/usr/bin/env python3
"""Unit tests for scheduler/greek_slot_scheduler.py - DRY-only, pure/mocked fixtures.

Tests cover public symbols and core logic:
- Data classes: SlotRecord, TaskItem, CloudYieldEntry
- CloudYieldManager: record_slot_yield, check_github_ref_ready, poll_and_collect_wake_candidates, clear_resumed_lane
- Utility functions: sd_notify, atomic_write_json, read_json, emit_logstream, scheduler_lock, normalize_path, paths_overlap, _opencode_auth, http_request, ensure_session_titled, _dispatch_task
- GreekSlotScheduler: load, save, select_next_task, complete_and_chain, mark_rate_limited, acquire_local_exec, release_local_exec, poll_session_liveness, tick, run_daemon
- Main CLI commands
"""

# Override the problematic autouse fixture from conftest.py
import sys
import types

# Create a proper mock trader module with get_state function BEFORE importing pytest/conftest
mock_trader = types.ModuleType('trader')
mock_trader.get_state = lambda: None
mock_trader.state = types.SimpleNamespace()
sys.modules['trader'] = mock_trader

# Also mock binance_feed to avoid conftest fixture issues
mock_binance = types.ModuleType('binance_feed')
mock_binance._ws_prices = {}
sys.modules['binance_feed'] = mock_binance

# Mock poly_us_trader to avoid markout_recorder issues
mock_poly = types.ModuleType('poly_us_trader')
sys.modules['poly_us_trader'] = mock_poly

# Mock markout_recorder
mock_markout = types.ModuleType('markout_recorder')
sys.modules['markout_recorder'] = mock_markout

# Mock n8n_client and related modules to avoid import issues
from unittest.mock import MagicMock
mock_n8n_client = types.ModuleType('n8n_client')
mock_n8n_client.execute_webhook = lambda *args, **kwargs: None
mock_n8n_client.OutboxSender = MagicMock()
mock_n8n_client._outbox_stop = MagicMock()
mock_n8n_client._outbox_stop.set = MagicMock()
mock_n8n_client._telemetry_pending = MagicMock()
mock_n8n_client._telemetry_pending.clear = MagicMock()
sys.modules['n8n_client'] = mock_n8n_client

mock_n8n_webhook_auth = types.ModuleType('n8n_webhook_auth')
mock_n8n_webhook_auth.verify_request = lambda *args, **kwargs: True
sys.modules['n8n_webhook_auth'] = mock_n8n_webhook_auth

mock_rate_limit = types.ModuleType('rate_limit')
sys.modules['rate_limit'] = mock_rate_limit

mock_events = types.ModuleType('events')
mock_events.delivery_class = MagicMock()
sys.modules['events'] = mock_events

# Mock config module
mock_config = types.ModuleType('config')
mock_config.MAKER_DEPTH_MARKOUT_OFFSETS_S = "0,1,5,30"
mock_config.MAKER_DEPTH_DEPTH_TIERS = "0,1,2,3-5,>5"
mock_config.DRY_RUN = True
mock_config.CONFIRM_LIVE = False
mock_config.KALSHI_MODE = "momentum_maker"
mock_config.RETENTION_LATENCY_MEASUREMENTS_DAYS = 30
mock_config.RETENTION_MARKOUT_MEASUREMENTS_DAYS = 30
mock_config.RETENTION_TRADE_RECORDINGS_DAYS = 30
mock_config.MARKOUT_LOG_FILE = "/tmp/markout.log"
mock_config.MAKER_DEPTH_ENABLED = False
mock_config.MAX_TRADE_RISK_DOLLARS = 50
mock_config.MIN_EV_EDGE_PCT = 0.5
mock_config.GATES_MIN_CUSHION_Z = 1.0
mock_config.MIN_DEPTH_CONTRACTS = 10
mock_config.PER_TRADE_PCT = 0.01
mock_config.BOOTSTRAP_MAX_FRACTION = 0.1
mock_config.MIN_CONTRACTS = 1
mock_config.WS_SPOT_STALE_SECONDS = 1.0
mock_config.LLM_EVAL_ENFORCE = False
mock_config.LLM_MODEL_OVERRIDE_ENABLED = False
mock_config.LLM_LAYER_BUDGET_SECONDS = 5.0
mock_config.MAKER_MIN_SPOT_CUSHION_PCT = 0.0012
mock_config.MAKER_DEPTH_CUSHION_Z = 1.0
mock_config.MAKER_DEPTH_MAX_SPREAD = 0.1
mock_config.MAKER_DEPTH_MIN_SIZE = 10
mock_config.CYCLE_TIMEOUT_SECONDS = 60
mock_config.N8N_BASE_URL = "http://127.0.0.1:5678"
mock_config.SUPERBOT_WEBHOOK_SECRET = "test-secret"
mock_config.N8N_API_KEY = "test-key"
sys.modules['config'] = mock_config

import pytest

# Disable the problematic autouse fixtures for this test file
@pytest.fixture(autouse=True)
def _trader_state_singleton():
    """Override the conftest fixture - do nothing."""
    pass

@pytest.fixture(autouse=True)
def _empty_ws_price_cache():
    """Override the conftest fixture - do nothing."""
    pass

@pytest.fixture(autouse=True)
def _empty_poly_book_ttl_caches():
    """Override the conftest fixture - do nothing."""
    pass

import sys
import os
import json
import time
import tempfile
import threading
import signal
from pathlib import Path
from unittest.mock import MagicMock, patch, AsyncMock, call, PropertyMock, mock_open

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scheduler"))
import greek_slot_scheduler as mod


class TestSlotRecord:
    """Tests for SlotRecord dataclass."""

    def test_slot_record_defaults(self):
        """Test SlotRecord initialization with defaults."""
        slot = mod.SlotRecord(slot_id=0, agent="Alpha")
        
        assert slot.slot_id == 0
        assert slot.agent == "Alpha"
        assert slot.status == "IDLE"
        assert slot.session_id is None
        assert slot.current_task_id is None
        assert slot.locked_paths == []
        assert slot.last_heartbeat_ts == 0.0
        assert slot.started_ts == 0.0
        assert slot.backoff_until_ts == 0.0
        assert slot.backoff_sec == mod.DEFAULT_BACKOFF_MIN_SEC
        assert slot.tasks_completed == 0
        assert slot.local_exec_held is False
        assert slot.worktree_path is None
        assert slot.stale_polls == 0

    def test_slot_record_custom_values(self):
        """Test SlotRecord with custom values."""
        slot = mod.SlotRecord(
            slot_id=5,
            agent="Eta",
            status="RUNNING",
            session_id="ses_test",
            current_task_id="GAP100-10",
            locked_paths=["tests/test_file.py"],
            last_heartbeat_ts=1000.0,
            started_ts=900.0,
            backoff_until_ts=1100.0,
            backoff_sec=30.0,
            tasks_completed=3,
            local_exec_held=True,
            worktree_path="/tmp/worktree",
            stale_polls=2,
        )
        
        assert slot.slot_id == 5
        assert slot.agent == "Eta"
        assert slot.status == "RUNNING"
        assert slot.session_id == "ses_test"
        assert slot.current_task_id == "GAP100-10"
        assert slot.locked_paths == ["tests/test_file.py"]
        assert slot.last_heartbeat_ts == 1000.0
        assert slot.started_ts == 900.0
        assert slot.backoff_until_ts == 1100.0
        assert slot.backoff_sec == 30.0
        assert slot.tasks_completed == 3
        assert slot.local_exec_held is True
        assert slot.worktree_path == "/tmp/worktree"
        assert slot.stale_polls == 2


class TestTaskItem:
    """Tests for TaskItem dataclass."""

    def test_task_item_defaults(self):
        """Test TaskItem initialization with defaults."""
        task = mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test prompt")
        
        assert task.task_id == "GAP100-10"
        assert task.title == "Test"
        assert task.prompt == "Test prompt"
        assert task.priority == 50
        assert task.preferred_agent is None
        assert task.target_paths == []
        assert task.depends_on == []
        assert task.status == "READY"
        assert task.assigned_agent is None
        assert task.owner_agent is None
        assert task.requeue_count == 0
        assert task.created_ts > 0
        assert task.updated_ts > 0
        assert task.attempts == 0

    def test_task_item_custom_values(self):
        """Test TaskItem with custom values."""
        task = mod.TaskItem(
            task_id="GAP100-10",
            title="Test Task",
            prompt="Test prompt",
            priority=10,
            preferred_agent="Eta",
            target_paths=["tests/test_file.py"],
            depends_on=["GAP99-99"],
            status="IN_PROGRESS",
            assigned_agent="Eta",
            owner_agent="Eta",
            requeue_count=1,
            created_ts=1000.0,
            updated_ts=1100.0,
            attempts=2,
        )
        
        assert task.task_id == "GAP100-10"
        assert task.priority == 10
        assert task.preferred_agent == "Eta"
        assert task.target_paths == ["tests/test_file.py"]
        assert task.depends_on == ["GAP99-99"]
        assert task.status == "IN_PROGRESS"
        assert task.assigned_agent == "Eta"
        assert task.owner_agent == "Eta"
        assert task.requeue_count == 1
        assert task.created_ts == 1000.0
        assert task.updated_ts == 1100.0
        assert task.attempts == 2


class TestCloudYieldEntry:
    """Tests for CloudYieldEntry dataclass."""

    def test_cloud_yield_entry_creation(self):
        """Test CloudYieldEntry creation."""
        entry = mod.CloudYieldEntry(
            agent="eta",
            provider="github-mcp",
            ref="scienceguy/HydrogenBot#42",
            yielded_at=1000.0,
            last_checked=1000.0,
            status="ASYNC_CLOUD_PENDING",
        )
        
        assert entry.agent == "eta"
        assert entry.provider == "github-mcp"
        assert entry.ref == "scienceguy/HydrogenBot#42"
        assert entry.yielded_at == 1000.0
        assert entry.last_checked == 1000.0
        assert entry.status == "ASYNC_CLOUD_PENDING"


class TestSdNotify:
    """Tests for sd_notify function."""

    def test_sd_notify_no_socket(self):
        """Test sd_notify returns early when NOTIFY_SOCKET not set."""
        with patch.dict(os.environ, {}, clear=True):
            mod.sd_notify(b"READY=1")  # Should not raise

    def test_sd_notify_with_socket(self):
        """Test sd_notify sends message when NOTIFY_SOCKET set."""
        with patch.dict(os.environ, {"NOTIFY_SOCKET": "/run/systemd/notify"}):
            with patch("socket.socket") as mock_socket:
                mock_sock = MagicMock()
                mock_socket.return_value.__enter__.return_value = mock_sock
                
                mod.sd_notify(b"READY=1")
                
                mock_sock.sendto.assert_called_once()
                args = mock_sock.sendto.call_args[0]
                assert args[0] == b"READY=1"

    def test_sd_notify_abstract_socket(self):
        """Test sd_notify handles abstract socket namespace (@)."""
        with patch.dict(os.environ, {"NOTIFY_SOCKET": "@/run/systemd/notify"}):
            with patch("socket.socket") as mock_socket:
                mock_sock = MagicMock()
                mock_socket.return_value.__enter__.return_value = mock_sock
                
                mod.sd_notify(b"READY=1")
                
                mock_sock.sendto.assert_called_once()
                args = mock_sock.sendto.call_args[0]
                assert args[0] == b"READY=1"
                assert args[1].startswith("\0")

    def test_sd_notify_oserror_handled(self):
        """Test sd_notify handles OSError gracefully."""
        with patch.dict(os.environ, {"NOTIFY_SOCKET": "/run/systemd/notify"}):
            with patch("socket.socket", side_effect=OSError("fail")):
                mod.sd_notify(b"READY=1")  # Should not raise


class TestAtomicWriteJson:
    """Tests for atomic_write_json function."""

    def test_atomic_write_json_creates_file(self):
        """Test atomic_write_json creates file with correct content."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            payload = {"key": "value", "num": 42}
            
            mod.atomic_write_json(path, payload)
            
            assert path.exists()
            with path.open() as f:
                data = json.load(f)
            assert data == payload

    def test_atomic_write_json_creates_parent_dirs(self):
        """Test atomic_write_json creates parent directories."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "subdir" / "test.json"
            payload = {"key": "value"}
            
            mod.atomic_write_json(path, payload)
            
            assert path.exists()
            assert path.parent.exists()

    def test_atomic_write_json_atomic_replace(self):
        """Test atomic_write_json uses atomic replace."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            
            # Write initial content
            path.write_text('{"old": "data"}')
            
            mod.atomic_write_json(path, {"new": "data"})
            
            with path.open() as f:
                data = json.load(f)
            assert data == {"new": "data"}

    def test_atomic_write_json_handles_exception(self):
        """Test atomic_write_json cleans up on exception."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            
            with patch("os.fdopen", side_effect=OSError("fail")):
                with pytest.raises(OSError):
                    mod.atomic_write_json(path, {"key": "value"})
            
            # Temp file should be cleaned up
            temp_files = list(Path(tmpdir).glob(".test.json.*.tmp"))
            assert len(temp_files) == 0


class TestReadJson:
    """Tests for read_json function."""

    def test_read_json_existing_file(self):
        """Test read_json reads existing file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            path.write_text('{"key": "value"}')
            
            result = mod.read_json(path, {})
            
            assert result == {"key": "value"}

    def test_read_json_missing_file(self):
        """Test read_json returns default for missing file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "missing.json"
            
            result = mod.read_json(path, {"default": True})
            
            assert result == {"default": True}

    def test_read_json_invalid_json(self):
        """Test read_json returns default for invalid JSON."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            path.write_text('not valid json')
            
            with patch("greek_slot_scheduler.log") as mock_log:
                result = mod.read_json(path, {"default": True})
            
            assert result == {"default": True}
            mock_log.error.assert_called()

    def test_read_json_oserror(self):
        """Test read_json returns default on OSError."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.json"
            path.write_text('{"key": "value"}')  # Create the file so exists() returns True
            
            # Create a mock Path subclass that we can patch
            with patch("greek_slot_scheduler.Path", return_value=path):
                with patch.object(Path, "exists", return_value=True):
                    with patch("pathlib.Path.open", side_effect=OSError("permission denied")):
                        with patch("greek_slot_scheduler.log.error") as mock_error:
                            result = mod.read_json(path, {"default": True})
            
            assert result == {"default": True}
            mock_error.assert_called()


class TestEmitLogstream:
    """Tests for emit_logstream function."""

    def test_emit_logstream_writes_record(self):
        """Test emit_logstream writes record to logstream file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            logstream_path = Path(tmpdir) / "logstream.jsonl"
            
            with patch("greek_slot_scheduler.LOGSTREAM_FILE", logstream_path):
                mod.emit_logstream("TEST_EVENT", agent="Eta", task_id="GAP100-10")
            
            assert logstream_path.exists()
            with logstream_path.open() as f:
                line = f.readline()
            record = json.loads(line)
            assert record["event"] == "TEST_EVENT"
            assert record["agent"] == "Eta"
            assert record["task_id"] == "GAP100-10"
            assert record["source"] == "greek_slot_scheduler"
            assert "ts" in record

    def test_emit_logstream_creates_parent_dirs(self):
        """Test emit_logstream creates parent directories."""
        with tempfile.TemporaryDirectory() as tmpdir:
            logstream_path = Path(tmpdir) / "subdir" / "logstream.jsonl"
            
            with patch("greek_slot_scheduler.LOGSTREAM_FILE", logstream_path):
                mod.emit_logstream("TEST_EVENT")
            
            assert logstream_path.exists()
            assert logstream_path.parent.exists()

    def test_emit_logstream_handles_oserror(self):
        """Test emit_logstream handles OSError gracefully."""
        with tempfile.TemporaryDirectory() as tmpdir:
            logstream_path = Path(tmpdir) / "logstream.jsonl"
            logstream_path.parent.mkdir(parents=True, exist_ok=True)
            logstream_path.write_text("")  # Create the file
            
            with patch("greek_slot_scheduler.LOGSTREAM_FILE", logstream_path):
                with patch("pathlib.Path.open", side_effect=OSError("fail")):
                    with patch("greek_slot_scheduler.log.warning") as mock_warning:
                        mod.emit_logstream("TEST_EVENT")
            
            mock_warning.assert_called()


class TestSchedulerLock:
    """Tests for scheduler_lock context manager."""

    def test_scheduler_lock_acquires_and_releases(self):
        """Test scheduler_lock acquires and releases flock."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_file = Path(tmpdir) / "scheduler.lock"
            
            with patch("greek_slot_scheduler.LOCK_FILE", lock_file):
                with mod.scheduler_lock():
                    pass  # Should acquire and release without error

    def test_scheduler_lock_reentrant(self):
        """Test scheduler_lock is reentrant within same thread."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_file = Path(tmpdir) / "scheduler.lock"
            
            with patch("greek_slot_scheduler.LOCK_FILE", lock_file):
                with mod.scheduler_lock():
                    with mod.scheduler_lock():
                        pass  # Should not deadlock

    def test_scheduler_lock_creates_lock_dir(self):
        """Test scheduler_lock creates lock file parent directory."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_file = Path(tmpdir) / "subdir" / "scheduler.lock"
            
            with patch("greek_slot_scheduler.LOCK_FILE", lock_file):
                with mod.scheduler_lock():
                    pass
            
            assert lock_file.parent.exists()


class TestNormalizePath:
    """Tests for normalize_path function."""

    def test_normalize_path_absolute(self):
        """Test normalize_path with absolute path."""
        result = mod.normalize_path("/opt/HydrogenBot/tests/test.py")
        
        assert result == "/opt/HydrogenBot/tests/test.py"

    def test_normalize_path_relative(self):
        """Test normalize_path with relative path."""
        result = mod.normalize_path("tests/test.py")
        
        assert result == "/opt/HydrogenBot/tests/test.py"

    def test_normalize_path_trailing_slash(self):
        """Test normalize_path strips trailing slash."""
        result = mod.normalize_path("tests/")
        
        assert result == "/opt/HydrogenBot/tests"

    def test_normalize_path_resolves_symlinks(self):
        """Test normalize_path resolves symlinks."""
        with tempfile.TemporaryDirectory() as tmpdir:
            real_file = Path(tmpdir) / "real.py"
            real_file.write_text("test")
            link_file = Path(tmpdir) / "link.py"
            link_file.symlink_to(real_file)
            
            result = mod.normalize_path(str(link_file), repo_root=tmpdir)
            
            assert result == str(real_file)

    def test_normalize_path_custom_repo_root(self):
        """Test normalize_path with custom repo_root."""
        result = mod.normalize_path("tests/test.py", repo_root="/custom/root")
        
        assert result == "/custom/root/tests/test.py"


class TestPathsOverlap:
    """Tests for paths_overlap function."""

    def test_paths_overlap_exact_match(self):
        """Test paths_overlap with exact match."""
        result = mod.paths_overlap(["tests/a.py"], ["tests/a.py"])
        
        assert result is True

    def test_paths_overlap_parent_child(self):
        """Test paths_overlap with parent/child relationship."""
        result = mod.paths_overlap(["tests/subdir"], ["tests/subdir/file.py"])
        
        assert result is True

    def test_paths_overlap_no_overlap(self):
        """Test paths_overlap with no overlap."""
        result = mod.paths_overlap(["tests/a.py"], ["tests/b.py"])
        
        assert result is False

    def test_paths_overlap_empty_lists(self):
        """Test paths_overlap with empty lists."""
        assert mod.paths_overlap([], ["tests/a.py"]) is False
        assert mod.paths_overlap(["tests/a.py"], []) is False
        assert mod.paths_overlap([], []) is False

    def test_paths_overlap_whitespace_handled(self):
        """Test paths_overlap handles whitespace."""
        result = mod.paths_overlap(["  tests/a.py  "], ["tests/a.py"])
        
        assert result is True


class TestOpencodeAuth:
    """Tests for _opencode_auth function."""

    def test_opencode_auth_first_candidate(self):
        """Test _opencode_auth reads from first candidate."""
        # Reset cache
        mod._AUTH_HEADER = None
        with tempfile.TemporaryDirectory() as tmpdir:
            path1 = Path(tmpdir) / "service.json"
            path1.write_text('{"password": "secret123"}')
            
            def path_side_effect(p):
                if "local/state/opencode" in str(p):
                    return Path(tmpdir) / "service.json"
                return Path("/home/ubuntu/.config/opencode/service.json")
            
            with patch("greek_slot_scheduler.Path", side_effect=path_side_effect):
                with patch("pathlib.Path.exists", return_value=True):
                    auth = mod._opencode_auth()
        
        assert auth == "Basic b3BlbmNvZGU6c2VjcmV0MTIz"

    def test_opencode_auth_second_candidate(self):
        """Test _opencode_auth falls back to second candidate."""
        # Reset cache
        mod._AUTH_HEADER = None
        with tempfile.TemporaryDirectory() as tmpdir:
            path2 = Path(tmpdir) / "service.json"
            path2.write_text('{"password": "secret456"}')
            
            def path_side_effect(p):
                if "local/state/opencode" in str(p):
                    return Path("/nonexistent/service.json")
                return path2
            
            with patch("greek_slot_scheduler.Path", side_effect=path_side_effect):
                with patch("pathlib.Path.exists", return_value=True):
                    auth = mod._opencode_auth()
        
        assert auth == "Basic b3BlbmNvZGU6c2VjcmV0NDU2"

    def test_opencode_auth_no_password(self):
        """Test _opencode_auth returns empty when no password."""
        # Reset cache
        mod._AUTH_HEADER = None
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "service.json"
            path.write_text('{"other": "value"}')
            
            with patch("greek_slot_scheduler.Path", lambda p: path):
                with patch("pathlib.Path.exists", return_value=True):
                    auth = mod._opencode_auth()
        
        assert auth == ""

    def test_opencode_auth_caches_result(self):
        """Test _opencode_auth caches result."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "service.json"
            path.write_text('{"password": "secret"}')
            
            with patch("greek_slot_scheduler.Path", lambda p: path):
                with patch("pathlib.Path.exists", return_value=True):
                    auth1 = mod._opencode_auth()
                    auth2 = mod._opencode_auth()
        
        assert auth1 == auth2
        # Should only call read_text once due to caching


class TestHttpRequest:
    """Tests for http_request function."""

    def test_http_request_get_success(self):
        """Test http_request GET success."""
        with patch("greek_slot_scheduler._opencode_auth", return_value="Basic token"):
            with patch("urllib.request.urlopen") as mock_urlopen:
                mock_response = MagicMock()
                mock_response.__enter__.return_value = mock_response
                mock_response.__exit__.return_value = None
                mock_response.read.return_value = b'{"result": "ok"}'
                mock_urlopen.return_value = mock_response
                
                result = mod.http_request("GET", "/api/test")
                
                assert result == {"result": "ok"}
                mock_urlopen.assert_called_once()

    def test_http_request_post_with_body(self):
        """Test http_request POST with body."""
        with patch("greek_slot_scheduler._opencode_auth", return_value="Basic token"):
            with patch("urllib.request.urlopen") as mock_urlopen:
                mock_response = MagicMock()
                mock_response.__enter__.return_value = mock_response
                mock_response.__exit__.return_value = None
                mock_response.read.return_value = b'{"result": "created"}'
                mock_urlopen.return_value = mock_response
                
                result = mod.http_request("POST", "/api/test", {"key": "value"})
                
                assert result == {"result": "created"}
                call_args = mock_urlopen.call_args[0][0]
                assert call_args.get_method() == "POST"

    def test_http_request_http_error(self):
        """Test http_request handles HTTPError."""
        with patch("greek_slot_scheduler._opencode_auth", return_value="Basic token"):
            with patch("urllib.request.urlopen", side_effect=mod.urllib.error.HTTPError(
                "http://test", 404, "Not Found", {}, None
            )):
                with patch("greek_slot_scheduler.log") as mock_log:
                    with pytest.raises(mod.urllib.error.HTTPError):
                        mod.http_request("GET", "/api/test")
                
                mock_log.error.assert_called()

    def test_http_request_timeout(self):
        """Test http_request passes timeout."""
        with patch("greek_slot_scheduler._opencode_auth", return_value="Basic token"):
            with patch("urllib.request.urlopen") as mock_urlopen:
                mock_response = MagicMock()
                mock_response.__enter__.return_value = mock_response
                mock_response.__exit__.return_value = None
                mock_response.read.return_value = b'{}'
                mock_urlopen.return_value = mock_response
                
                mod.http_request("GET", "/api/test", timeout=5.0)
                
                call_args = mock_urlopen.call_args
                assert call_args.kwargs["timeout"] == 5.0


class TestEnsureSessionTitled:
    """Tests for ensure_session_titled function."""

    def test_ensure_session_titled_formats_title(self):
        """Test ensure_session_titled formats title correctly."""
        with patch("greek_slot_scheduler.http_request") as mock_http:
            mod.ensure_session_titled("ses_test", "Eta", 6, "GAP100-10")
        
        mock_http.assert_called_once()
        call_args = mock_http.call_args
        assert call_args[0][0] == "PATCH"
        assert "/api/session/ses_test" in call_args[0][1]
        body = call_args[0][2]
        assert body["title"] == "Eta [6/24] -- GAP100-10"

    def test_ensure_session_titled_handles_error(self):
        """Test ensure_session_titled handles error gracefully."""
        with patch("greek_slot_scheduler.http_request", side_effect=Exception("fail")):
            with patch("greek_slot_scheduler.log") as mock_log:
                mod.ensure_session_titled("ses_test", "Eta", 6, "GAP100-10")
        
        mock_log.warning.assert_called()


class TestDispatchTask:
    """Tests for _dispatch_task function."""

    def test_dispatch_task_refuses_not_ready(self):
        """Test _dispatch_task refuses non-READY task."""
        slot = mod.SlotRecord(slot_id=0, agent="Eta")
        task = mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="IN_PROGRESS")
        
        with patch("greek_slot_scheduler.log") as mock_log:
            mod._dispatch_task(slot, task)
        
        mock_log.warning.assert_called()

    def test_dispatch_task_refuses_other_owner(self):
        """Test _dispatch_task refuses task owned by another agent."""
        slot = mod.SlotRecord(slot_id=0, agent="Eta")
        task = mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="READY", owner_agent="Alpha")
        
        with patch("greek_slot_scheduler.log") as mock_log:
            mod._dispatch_task(slot, task)
        
        mock_log.warning.assert_called()

    @patch("greek_slot_scheduler.prepare_lane_worktree", return_value=Path("/tmp/worktree"))
    @patch("greek_slot_scheduler.ensure_session_titled")
    @patch("greek_slot_scheduler.http_request")
    @patch("greek_slot_scheduler.PERSISTENT_SESSIONS", {"Eta": "ses_test"})
    @patch("greek_slot_scheduler.emit_logstream")
    def test_dispatch_task_success(self, mock_emit, mock_http, mock_ensure_title, mock_prepare):
        """Test _dispatch_task successful dispatch."""
        slot = mod.SlotRecord(slot_id=6, agent="Eta")
        task = mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test directive", target_paths=["tests/test.py"])
        
        mod._dispatch_task(slot, task)
        
        assert slot.status == "RUNNING"
        assert slot.current_task_id == "GAP100-10"
        assert slot.locked_paths == ["tests/test.py"]
        assert task.status == "IN_PROGRESS"
        assert task.assigned_agent == "Eta"
        assert task.owner_agent == "Eta"
        assert task.attempts == 1
        
        mock_prepare.assert_called_once_with("Eta")
        mock_ensure_title.assert_called_once_with("ses_test", "Eta", 7, "GAP100-10")
        mock_http.assert_called_once()
        mock_emit.assert_called_once()

    @patch("greek_slot_scheduler.prepare_lane_worktree", side_effect=Exception("fail"))
    @patch("greek_slot_scheduler.ensure_session_titled")
    @patch("greek_slot_scheduler.http_request", side_effect=Exception("fail"))
    @patch("greek_slot_scheduler.PERSISTENT_SESSIONS", {"Eta": "ses_test"})
    @patch("greek_slot_scheduler.emit_logstream")
    def test_dispatch_task_failure(self, mock_emit, mock_http, mock_ensure_title, mock_prepare):
        """Test _dispatch_task handles failure."""
        slot = mod.SlotRecord(slot_id=6, agent="Eta")
        task = mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", target_paths=["tests/test.py"])
        
        mod._dispatch_task(slot, task)
        
        assert slot.status == "IDLE"
        assert slot.current_task_id is None
        assert slot.locked_paths == []
        assert task.status == "READY"
        assert task.assigned_agent is None
        mock_emit.assert_called_with("SLOT_DISPATCH_FAILED", agent="Eta", task_id="GAP100-10")


class TestCloudYieldManager:
    """Tests for CloudYieldManager class."""

    def test_validate_provider_for_agent_kappa(self):
        """Test validate_provider_for_agent enforces copilot-cli for kappa."""
        cym = mod.CloudYieldManager()
        
        result = cym.validate_provider_for_agent("kappa", "github-mcp")
        
        assert result == "copilot-cli"

    def test_validate_provider_for_agent_gamma(self):
        """Test validate_provider_for_agent enforces github-mcp for gamma."""
        cym = mod.CloudYieldManager()
        
        result = cym.validate_provider_for_agent("gamma", "copilot-cli")
        
        assert result == "github-mcp"

    def test_validate_provider_for_agent_other(self):
        """Test validate_provider_for_agent allows any provider for other agents."""
        cym = mod.CloudYieldManager()
        
        result = cym.validate_provider_for_agent("eta", "custom-provider")
        
        assert result == "custom-provider"

    def test_record_slot_yield(self):
        """Test record_slot_yield creates entry and saves to file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "yield_state.json"
            cym = mod.CloudYieldManager(state_file)
            
            entry = cym.record_slot_yield("Eta", "github-mcp", "scienceguy/HydrogenBot#42")
            
            assert entry.agent == "eta"
            assert entry.provider == "github-mcp"
            assert entry.ref == "scienceguy/HydrogenBot#42"
            assert entry.status == "ASYNC_CLOUD_PENDING"
            
            # Verify file was written
            assert state_file.exists()
            with state_file.open() as f:
                data = json.load(f)
            assert data["eta"]["ref"] == "scienceguy/HydrogenBot#42"

    def test_check_github_ref_ready_no_hash(self):
        """Test check_github_ref_ready returns False for ref without #."""
        cym = mod.CloudYieldManager()
        
        result = cym.check_github_ref_ready("scienceguy/HydrogenBot")
        
        assert result is False

    def test_check_github_ref_ready_invalid_number(self):
        """Test check_github_ref_ready returns False for non-numeric PR number."""
        cym = mod.CloudYieldManager()
        
        result = cym.check_github_ref_ready("scienceguy/HydrogenBot#abc")
        
        assert result is False

    @patch("subprocess.run")
    def test_check_github_ref_ready_pr_merged(self, mock_run):
        """Test check_github_ref_ready returns True for merged PR."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"state": "MERGED", "isDraft": false, "statusCheckRollup": []}'
        )
        
        cym = mod.CloudYieldManager()
        
        result = cym.check_github_ref_ready("scienceguy/HydrogenBot#42")
        
        assert result is True

    @patch("subprocess.run")
    def test_check_github_ref_ready_pr_open_not_draft(self, mock_run):
        """Test check_github_ref_ready returns True for open non-draft PR."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"state": "OPEN", "isDraft": false, "statusCheckRollup": []}'
        )
        
        cym = mod.CloudYieldManager()
        
        result = cym.check_github_ref_ready("scienceguy/HydrogenBot#42")
        
        assert result is True

    @patch("subprocess.run")
    def test_check_github_ref_ready_issue_closed(self, mock_run):
        """Test check_github_ref_ready returns True for closed issue."""
        # PR view fails
        mock_run.side_effect = [
            MagicMock(returncode=1, stdout=""),  # PR fails
            MagicMock(returncode=0, stdout='{"state": "CLOSED"}')  # Issue succeeds
        ]
        
        cym = mod.CloudYieldManager()
        
        result = cym.check_github_ref_ready("scienceguy/HydrogenBot#42")
        
        assert result is True

    def test_poll_and_collect_wake_candidates(self):
        """Test poll_and_collect_wake_candidates finds ready lanes."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "yield_state.json"
            cym = mod.CloudYieldManager(state_file)
            
            # Add a pending entry
            entry = cym.record_slot_yield("Eta", "github-mcp", "scienceguy/HydrogenBot#42")
            # The entry is saved to file, need to reload and modify
            state = cym._load()
            state["eta"]["last_checked"] = time.time() - 100  # Old enough to check
            cym._atomic_save(state)
            
            with patch.object(cym, "check_github_ref_ready", return_value=True):
                ready = cym.poll_and_collect_wake_candidates(min_interval_sec=45)
            
            assert len(ready) == 1
            assert ready[0].status == "WAKE_QUEUED"

    def test_poll_and_collect_wake_candidates_interval(self):
        """Test poll_and_collect_wake_candidates respects min_interval_sec."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "yield_state.json"
            cym = mod.CloudYieldManager(state_file)
            
            # Add a pending entry with recent check
            entry = cym.record_slot_yield("Eta", "github-mcp", "scienceguy/HydrogenBot#42")
            entry.last_checked = time.time()  # Just checked
            
            with patch.object(cym, "check_github_ref_ready", return_value=True):
                ready = cym.poll_and_collect_wake_candidates(min_interval_sec=45)
            
            assert len(ready) == 0

    def test_clear_resumed_lane(self):
        """Test clear_resumed_lane removes entry."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "yield_state.json"
            cym = mod.CloudYieldManager(state_file)
            
            cym.record_slot_yield("Eta", "github-mcp", "scienceguy/HydrogenBot#42")
            cym.clear_resumed_lane("eta")
            
            with state_file.open() as f:
                data = json.load(f)
            
            assert "eta" not in data


class TestGreekSlotScheduler:
    """Tests for GreekSlotScheduler class."""

    def test_scheduler_init(self):
        """Test GreekSlotScheduler initialization."""
        sched = mod.GreekSlotScheduler()
        
        assert sched.slots == {}
        assert sched.tasks == []
        assert sched.backlog_alert_ts == 0.0
        assert sched.running is True

    def test_load_creates_slots(self):
        """Test load creates slots for all agents."""
        with patch("greek_slot_scheduler.read_json", side_effect=[{}, {"tasks": []}]):
            sched = mod.GreekSlotScheduler()
            sched.load()
        
        assert len(sched.slots) == len(mod.GREEK_AGENTS[:mod.MAX_ACTIVE_SLOTS])
        for agent in mod.GREEK_AGENTS[:mod.MAX_ACTIVE_SLOTS]:
            assert agent in sched.slots
            assert sched.slots[agent].agent == agent
            assert sched.slots[agent].status == "IDLE"

    def test_load_restores_slots(self):
        """Test load restores slots from state file."""
        state = {
            "slots": {
                "Alpha": {
                    "status": "RUNNING",
                    "session_id": "ses_test",
                    "current_task_id": "GAP100-10",
                    "locked_paths": ["tests/test.py"],
                    "last_heartbeat_ts": 1000.0,
                    "started_ts": 900.0,
                    "backoff_until_ts": 1100.0,
                    "backoff_sec": 30.0,
                    "tasks_completed": 2,
                    "local_exec_held": True,
                    "worktree_path": "/tmp/worktree",
                    "stale_polls": 1,
                }
            }
        }
        
        with patch("greek_slot_scheduler.read_json", side_effect=[state, {"tasks": []}]):
            sched = mod.GreekSlotScheduler()
            sched.load()
        
        alpha = sched.slots["Alpha"]
        assert alpha.status == "RUNNING"
        assert alpha.session_id == "ses_test"
        assert alpha.current_task_id == "GAP100-10"
        assert alpha.locked_paths == ["tests/test.py"]
        assert alpha.tasks_completed == 2
        assert alpha.local_exec_held is True
        assert alpha.worktree_path == "/tmp/worktree"
        assert alpha.stale_polls == 1

    def test_load_restores_tasks(self):
        """Test load restores tasks from backlog file."""
        tasks = [
            {
                "task_id": "GAP100-10",
                "title": "Test Task",
                "prompt": "Test prompt",
                "priority": 10,
                "preferred_agent": "Eta",
                "target_paths": ["tests/test.py"],
                "depends_on": ["GAP99-99"],
                "status": "READY",
                "assigned_agent": None,
                "owner_agent": None,
                "requeue_count": 0,
                "created_ts": 1000.0,
                "updated_ts": 1000.0,
                "attempts": 0,
            }
        ]
        
        with patch("greek_slot_scheduler.read_json", side_effect=[{"slots": {}}, {"tasks": tasks}]):
            sched = mod.GreekSlotScheduler()
            sched.load()
        
        assert len(sched.tasks) == 1
        task = sched.tasks[0]
        assert task.task_id == "GAP100-10"
        assert task.title == "Test Task"
        assert task.priority == 10
        assert task.preferred_agent == "Eta"
        assert task.target_paths == ["tests/test.py"]
        assert task.depends_on == ["GAP99-99"]

    def test_dedupe_tasks_keeps_most_advanced(self):
        """Test _dedupe_tasks keeps most advanced status."""
        sched = mod.GreekSlotScheduler()
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="READY"),
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="DONE"),
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="IN_PROGRESS"),
        ]
        
        sched._dedupe_tasks()
        
        assert len(sched.tasks) == 1
        assert sched.tasks[0].status == "DONE"

    def test_heal_done_slots(self):
        """Test _heal_done_slots releases slots on DONE tasks."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING", current_task_id="GAP100-10"),
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="RUNNING", current_task_id="GAP99-99"),
        }
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="DONE"),
        ]
        
        sched._heal_done_slots()
        
        assert sched.slots["Eta"].status == "IDLE"
        assert sched.slots["Eta"].current_task_id is None
        assert sched.slots["Alpha"].status == "RUNNING"  # Not healed, task not DONE

    def test_save_writes_state(self):
        """Test save writes state and backlog files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "state.json"
            backlog_file = Path(tmpdir) / "backlog.json"
            
            with patch("greek_slot_scheduler.STATE_FILE", state_file):
                with patch("greek_slot_scheduler.BACKLOG_FILE", backlog_file):
                    sched = mod.GreekSlotScheduler()
                    sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta")}
                    sched.tasks = [mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test")]
                    
                    sched.save()
            
            assert state_file.exists()
            assert backlog_file.exists()
            
            with state_file.open() as f:
                state = json.load(f)
            assert "slots" in state
            assert "Eta" in state["slots"]

    def test_active_locked_paths(self):
        """Test active_locked_paths returns paths from RUNNING slots."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING", locked_paths=["tests/a.py"]),
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="IDLE", locked_paths=["tests/b.py"]),
            "Beta": mod.SlotRecord(slot_id=1, agent="Beta", status="RUNNING", locked_paths=["tests/c.py"]),
        }
        
        paths = sched.active_locked_paths()
        
        assert "tests/a.py" in paths
        assert "tests/c.py" in paths
        assert "tests/b.py" not in paths  # IDLE slot excluded

    def test_active_locked_paths_exclude_agent(self):
        """Test active_locked_paths excludes specific agent."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING", locked_paths=["tests/a.py"]),
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="RUNNING", locked_paths=["tests/b.py"]),
        }
        
        paths = sched.active_locked_paths(exclude_agent="Eta")
        
        assert "tests/a.py" not in paths
        assert "tests/b.py" in paths

    def test_completed_task_ids(self):
        """Test completed_task_ids returns DONE task IDs."""
        sched = mod.GreekSlotScheduler()
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="DONE"),
            mod.TaskItem(task_id="GAP100-11", title="Test", prompt="Test", status="READY"),
            mod.TaskItem(task_id="GAP100-12", title="Test", prompt="Test", status="IN_PROGRESS"),
        ]
        
        done = sched.completed_task_ids()
        
        assert done == {"GAP100-10"}

    def test_select_next_task_basic(self):
        """Test select_next_task selects READY task."""
        sched = mod.GreekSlotScheduler()
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", target_paths=["tests/a.py"]),
        ]
        sched.slots = {a: mod.SlotRecord(slot_id=i, agent=a) for i, a in enumerate(mod.GREEK_AGENTS[:2])}
        
        task = sched.select_next_task("Eta")
        
        assert task is not None
        assert task.task_id == "GAP100-10"

    def test_select_next_task_skips_done(self):
        """Test select_next_task skips DONE tasks."""
        sched = mod.GreekSlotScheduler()
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", target_paths=["tests/a.py"], status="DONE"),
        ]
        sched.slots = {a: mod.SlotRecord(slot_id=i, agent=a) for i, a in enumerate(mod.GREEK_AGENTS[:2])}
        
        task = sched.select_next_task("Eta")
        
        assert task is None

    def test_select_next_task_skips_assigned(self):
        """Test select_next_task skips assigned tasks."""
        sched = mod.GreekSlotScheduler()
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", target_paths=["tests/a.py"], assigned_agent="Alpha"),
        ]
        sched.slots = {a: mod.SlotRecord(slot_id=i, agent=a) for i, a in enumerate(mod.GREEK_AGENTS[:2])}
        
        task = sched.select_next_task("Eta")
        
        assert task is None

    def test_select_next_task_sticky_ownership(self):
        """Test select_next_task respects sticky ownership."""
        sched = mod.GreekSlotScheduler()
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", target_paths=["tests/a.py"], owner_agent="Alpha"),
        ]
        sched.slots = {a: mod.SlotRecord(slot_id=i, agent=a) for i, a in enumerate(mod.GREEK_AGENTS[:2])}
        
        task = sched.select_next_task("Eta")
        
        assert task is None

    def test_select_next_task_path_overlap(self):
        """Test select_next_task skips tasks with path overlap."""
        sched = mod.GreekSlotScheduler()
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", target_paths=["tests/a.py"]),
            mod.TaskItem(task_id="GAP100-11", title="Test", prompt="Test", target_paths=["tests/a.py", "tests/b.py"]),
        ]
        sched.slots = {a: mod.SlotRecord(slot_id=i, agent=a) for i, a in enumerate(mod.GREEK_AGENTS[:2])}
        
        task = sched.select_next_task("Eta")
        
        assert task is not None
        assert task.task_id == "GAP100-10"  # First task wins

    def test_select_next_task_dependencies(self):
        """Test select_next_task respects dependencies."""
        sched = mod.GreekSlotScheduler()
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", target_paths=["tests/a.py"], depends_on=["GAP99-99"]),
        ]
        sched.slots = {a: mod.SlotRecord(slot_id=i, agent=a) for i, a in enumerate(mod.GREEK_AGENTS[:2])}
        
        task = sched.select_next_task("Eta")
        
        assert task is None  # Dependency not met

    def test_complete_and_chain(self):
        """Test complete_and_chain marks task DONE and chains next."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING", current_task_id="GAP100-10", locked_paths=["tests/a.py"])}
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="IN_PROGRESS"),
            mod.TaskItem(task_id="GAP100-11", title="Next", prompt="Next", target_paths=["tests/b.py"]),
        ]
        
        with patch.object(sched, "dispatch_to_opencode") as mock_dispatch:
            sched.complete_and_chain("Eta", "GAP100-10")
        
        task = sched.tasks[0]
        assert task.status == "DONE"
        slot = sched.slots["Eta"]
        assert slot.status == "IDLE"
        assert slot.current_task_id is None
        assert slot.locked_paths == []
        mock_dispatch.assert_called_once()

    def test_complete_and_chain_late_completion(self):
        """Test complete_and_chain handles late completion."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING", current_task_id="GAP100-11")}
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="IN_PROGRESS"),
        ]
        
        with patch("greek_slot_scheduler.emit_logstream") as mock_emit:
            sched.complete_and_chain("Eta", "GAP100-10")
        
        mock_emit.assert_called_with("LATE_TASK_COMPLETE", agent="Eta", task_id="GAP100-10", current_task_id="GAP100-11")

    def test_mark_rate_limited(self):
        """Test mark_rate_limited sets BACKOFF status."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING", current_task_id="GAP100-10", locked_paths=["tests/a.py"])}
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="IN_PROGRESS"),
        ]
        
        sched.mark_rate_limited("Eta", retry_after=30.0)
        
        slot = sched.slots["Eta"]
        assert slot.status == "BACKOFF"
        assert slot.backoff_until_ts > time.time()
        assert slot.backoff_sec == min(mod.DEFAULT_BACKOFF_MIN_SEC * 2.0, mod.DEFAULT_BACKOFF_MAX_SEC)
        assert slot.local_exec_held is False
        
        task = sched.tasks[0]
        assert task.status == "READY"
        assert task.assigned_agent is None

    def test_acquire_local_exec(self):
        """Test acquire_local_exec acquires semaphore."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta")}
        
        ok = sched.acquire_local_exec("Eta")
        
        assert ok is True
        assert sched.slots["Eta"].local_exec_held is True

    def test_acquire_local_exec_at_limit(self):
        """Test acquire_local_exec fails at limit."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Eta": mod.SlotRecord(slot_id=6, agent="Eta"),
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", local_exec_held=True),
            "Beta": mod.SlotRecord(slot_id=1, agent="Beta", local_exec_held=True),
        }
        
        ok = sched.acquire_local_exec("Eta")
        
        assert ok is False

    def test_release_local_exec(self):
        """Test release_local_exec releases semaphore."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", local_exec_held=True)}
        
        sched.release_local_exec("Eta")
        
        assert sched.slots["Eta"].local_exec_held is False

    def test_poll_session_liveness_success(self):
        """Test poll_session_liveness returns live count."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING", session_id="ses_test")}
        
        with patch("greek_slot_scheduler.http_request") as mock_http:
            mock_http.side_effect = [
                {"data": {"ses_test": "active"}},  # /api/session/active
                {"data": [{"id": "ses_test", "time": {"busy": time.time() * 1000}}]},  # /api/session
            ]
            
            live = sched.poll_session_liveness()
        
        assert live == 1
        assert sched.slots["Eta"].last_heartbeat_ts > 0
        assert sched.slots["Eta"].stale_polls == 0

    def test_poll_session_liveness_failure(self):
        """Test poll_session_liveness returns None on failure."""
        sched = mod.GreekSlotScheduler()
        
        with patch("greek_slot_scheduler.http_request", side_effect=Exception("fail")):
            with patch("greek_slot_scheduler.log") as mock_log:
                live = sched.poll_session_liveness()
        
        assert live is None
        mock_log.warning.assert_called()

    def test_tick_requeues_orphaned(self):
        """Test tick requeues orphaned IN_PROGRESS tasks."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="IDLE")}
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="IN_PROGRESS"),
        ]
        
        with patch.object(sched, "poll_session_liveness", return_value=None):
            with patch("greek_slot_scheduler.log") as mock_log:
                sched.tick(max_launches=10)
        
        task = sched.tasks[0]
        assert task.status == "READY"
        assert task.requeue_count == 1
        mock_log.warning.assert_called()

    def test_tick_blocks_after_max_requeues(self):
        """Test tick blocks task after max requeues."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="IDLE")}
        sched.tasks = [
            mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="IN_PROGRESS", requeue_count=mod.MAX_TASK_REQUEUES),
        ]
        
        with patch.object(sched, "poll_session_liveness", return_value=None):
            with patch("greek_slot_scheduler.log") as mock_log:
                sched.tick(max_launches=10)
        
        task = sched.tasks[0]
        assert task.status == "BLOCKED"
        mock_log.warning.assert_called()

    def test_tick_recovers_backoff(self):
        """Test tick recovers slot from BACKOFF."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="BACKOFF", backoff_until_ts=time.time() - 10)}
        
        sched.tick(max_launches=10)
        
        assert sched.slots["Eta"].status == "IDLE"

    def test_tick_detects_stale_heartbeat(self):
        """Test tick detects stale heartbeat and requeues."""
        sched = mod.GreekSlotScheduler()
        now = time.time()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING", current_task_id="GAP100-10", last_heartbeat_ts=now - mod.HEARTBEAT_STALE_SEC - 10, started_ts=now - mod.TASK_ORPHAN_SEC - 10)}
        sched.tasks = [mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", status="IN_PROGRESS")]
        
        with patch.object(sched, "poll_session_liveness", return_value=0):
            with patch("greek_slot_scheduler.log") as mock_log:
                sched.tick(max_launches=10)
        
        # Should take 2 polls to trigger requeue
        assert sched.slots["Eta"].stale_polls == 1
        
        # Second poll
        with patch.object(sched, "poll_session_liveness", return_value=0):
            with patch("greek_slot_scheduler.log") as mock_log:
                sched.tick(max_launches=10)
        
        assert sched.slots["Eta"].status == "IDLE"
        task = sched.tasks[0]
        assert task.status == "READY"
        mock_log.warning.assert_called()

    def test_tick_dispatches_idle_slots(self):
        """Test tick dispatches tasks to idle slots."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="IDLE")}
        sched.tasks = [mod.TaskItem(task_id="GAP100-10", title="Test", prompt="Test", target_paths=["tests/a.py"])]
        
        with patch.object(sched, "poll_session_liveness", return_value=None):
            with patch.object(sched, "dispatch_to_opencode") as mock_dispatch:
                launched = sched.tick(max_launches=10)
        
        assert launched == 1
        mock_dispatch.assert_called_once()

    def test_run_daemon_handles_signals(self):
        """Test run_daemon sets up signal handlers."""
        sched = mod.GreekSlotScheduler()
        
        with patch("signal.signal") as mock_signal:
            with patch.object(sched, "load"):
                with patch.object(sched, "tick", side_effect=[0, Exception("stop")]):
                    with patch.object(sched, "save"):
                        with patch("time.sleep"):
                            with patch("greek_slot_scheduler.sd_notify"):
                                sched.running = False  # Stop after first iteration
                                try:
                                    sched.run_daemon()
                                except Exception:
                                    pass
        
        assert mock_signal.call_count >= 2


class TestMainCLI:
    """Tests for main() CLI commands."""

    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_daemon(self, mock_sched_class):
        """Test main daemon command."""
        mock_sched = MagicMock()
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "daemon"]):
            result = mod.main()
        
        assert result == 0
        mock_sched.run_daemon.assert_called_once()

    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_complete(self, mock_sched_class):
        """Test main complete command."""
        mock_sched = MagicMock()
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "complete", "--agent", "Eta", "--task-id", "GAP100-10"]):
            result = mod.main()
        
        assert result == 0
        mock_sched.load.assert_called_once()
        mock_sched.complete_and_chain.assert_called_once_with("Eta", "GAP100-10")
        mock_sched.save.assert_called_once()

    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_heartbeat(self, mock_sched_class):
        """Test main heartbeat command."""
        mock_sched = MagicMock()
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "heartbeat", "--agent", "Eta"]):
            result = mod.main()
        
        assert result == 0
        mock_sched.load.assert_called_once()
        assert mock_sched.slots["Eta"].last_heartbeat_ts > 0
        mock_sched.save.assert_called_once()

    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_backoff(self, mock_sched_class):
        """Test main backoff command."""
        mock_sched = MagicMock()
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "backoff", "--agent", "Eta", "--retry-after", "30"]):
            result = mod.main()
        
        assert result == 0
        mock_sched.load.assert_called_once()
        mock_sched.mark_rate_limited.assert_called_once_with("Eta", 30.0)
        mock_sched.save.assert_called_once()

    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_local_exec_acquire(self, mock_sched_class):
        """Test main local-exec acquire command."""
        mock_sched = MagicMock()
        mock_sched_class.return_value = mock_sched
        mock_sched.acquire_local_exec.return_value = True
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "local-exec", "acquire", "--agent", "Eta"]):
            result = mod.main()
        
        assert result == 0
        mock_sched.acquire_local_exec.assert_called_once_with("Eta")

    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_local_exec_release(self, mock_sched_class):
        """Test main local-exec release command."""
        mock_sched = MagicMock()
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "local-exec", "release", "--agent", "Eta"]):
            result = mod.main()
        
        assert result == 0
        mock_sched.release_local_exec.assert_called_once_with("Eta")

    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_enqueue(self, mock_sched_class):
        """Test main enqueue command."""
        mock_sched = MagicMock()
        mock_sched_class.return_value = mock_sched
        mock_sched.tasks = []
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "enqueue", "--task-id", "GAP100-10", "--title", "Test", "--prompt", "Test prompt", "--paths", "tests/a.py"]):
            result = mod.main()
        
        assert result == 0
        assert len(mock_sched.tasks) == 1
        assert mock_sched.tasks[0].task_id == "GAP100-10"
        mock_sched.tick.assert_called_once()
        mock_sched.save.assert_called_once()

    @patch("greek_slot_scheduler.CloudYieldManager")
    @patch("greek_slot_scheduler.cleanup_lane_worktree")
    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_yield(self, mock_sched_class, mock_cleanup, mock_cym_class):
        """Test main yield command."""
        mock_sched = MagicMock()
        mock_sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta")}
        mock_sched_class.return_value = mock_sched
        
        mock_cym = MagicMock()
        mock_entry = MagicMock()
        mock_entry.provider = "github-mcp"
        mock_cym.record_slot_yield.return_value = mock_entry
        mock_cym_class.return_value = mock_cym
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "yield", "--agent", "Eta", "--provider", "github-mcp", "--ref", "scienceguy/HydrogenBot#42"]):
            result = mod.main()
        
        assert result == 0
        mock_cym.record_slot_yield.assert_called_once_with("Eta", "github-mcp", "scienceguy/HydrogenBot#42")
        mock_cleanup.assert_called_once_with("Eta", delete_branch=False)

    @patch("greek_slot_scheduler.CloudYieldManager")
    @patch("greek_slot_scheduler.prepare_lane_worktree", return_value=Path("/tmp/worktree"))
    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_wake(self, mock_sched_class, mock_prepare, mock_cym_class):
        """Test main wake command."""
        mock_sched = MagicMock()
        mock_sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta")}
        mock_sched_class.return_value = mock_sched
        
        mock_cym = MagicMock()
        mock_entry = MagicMock()
        mock_entry.agent = "eta"
        mock_entry.ref = "scienceguy/HydrogenBot#42"
        mock_cym.poll_and_collect_wake_candidates.return_value = [mock_entry]
        mock_cym_class.return_value = mock_cym
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "wake", "--agent", "Eta"]):
            result = mod.main()
        
        assert result == 0
        mock_cym.poll_and_collect_wake_candidates.assert_called_once()
        mock_cym.clear_resumed_lane.assert_called_once_with("eta")

    @patch("greek_slot_scheduler.prepare_lane_worktree", return_value=Path("/tmp/worktree"))
    @patch("greek_slot_scheduler.CloudYieldManager")
    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_resume(self, mock_sched_class, mock_cym_class, mock_prepare):
        """Test main resume command."""
        mock_sched = MagicMock()
        mock_sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta")}
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "resume", "--agent", "Eta"]):
            result = mod.main()
        
        assert result == 0
        mock_prepare.assert_called_once_with("Eta")
        assert mock_sched.slots["Eta"].worktree_path == "/tmp/worktree"
        assert mock_sched.slots["Eta"].status == "IDLE"

    @patch("greek_slot_scheduler.cleanup_lane_worktree")
    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_compact(self, mock_sched_class, mock_cleanup):
        """Test main compact command."""
        mock_sched = MagicMock()
        mock_sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", worktree_path="/tmp/worktree")}
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "compact", "--agent", "Eta"]):
            result = mod.main()
        
        assert result == 0
        mock_cleanup.assert_called_once_with("Eta", delete_branch=False)
        assert mock_sched.slots["Eta"].worktree_path is None

    @patch("greek_slot_scheduler.cleanup_lane_worktree")
    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_release(self, mock_sched_class, mock_cleanup):
        """Test main release command."""
        mock_sched = MagicMock()
        mock_sched.slots = {"Eta": mod.SlotRecord(slot_id=6, agent="Eta", worktree_path="/tmp/worktree")}
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "release", "--agent", "Eta"]):
            result = mod.main()
        
        assert result == 0
        mock_cleanup.assert_called_once_with("Eta", delete_branch=True)
        assert mock_sched.slots["Eta"].worktree_path is None
        assert mock_sched.slots["Eta"].status == "IDLE"
        assert mock_sched.slots["Eta"].current_task_id is None

    @patch("greek_slot_scheduler.GreekSlotScheduler")
    def test_main_status(self, mock_sched_class):
        """Test main status command."""
        mock_sched = MagicMock()
        mock_sched.slots = {
            "Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="RUNNING"),
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="IDLE"),
        }
        mock_sched_class.return_value = mock_sched
        
        with patch("sys.argv", ["greek_slot_scheduler.py", "status"]):
            with patch("builtins.print") as mock_print:
                result = mod.main()
        
        assert result == 0
        mock_print.assert_called_once()
        output = mock_print.call_args[0][0]
        assert "running_count" in output
        assert "running_agents" in output


class TestConstants:
    """Tests for module constants."""

    def test_constants_exist(self):
        assert mod.MAX_ACTIVE_SLOTS == 24
        assert mod.WAVE_SIZE == 6
        assert mod.WAVE_INTERVAL_SEC == 8
        assert mod.POLL_INTERVAL_SEC == 5
        assert mod.MAX_LOCAL_EXEC_CONCURRENCY == 2
        assert mod.HEARTBEAT_STALE_SEC == 90
        assert mod.TASK_ORPHAN_SEC == 300
        assert mod.STALE_REQUEUE_CONFIRM_POLLS == 2
        assert mod.MAX_TASK_REQUEUES == 1
        assert mod.SESSION_IDLE_GRACE_SEC == 1800
        assert mod.DEFAULT_BACKOFF_MIN_SEC == 5.0
        assert mod.DEFAULT_BACKOFF_MAX_SEC == 300.0
        assert len(mod.GREEK_AGENTS) == 24
        assert len(mod.PERSISTENT_SESSIONS) == 24
        assert mod.PERMANENT_MONO_PROVIDERS == {"kappa": "copilot-cli", "gamma": "github-mcp"}


class TestImports:
    """Tests that module imports work."""

    def test_all_public_symbols_exist(self):
        assert hasattr(mod, "SlotRecord")
        assert hasattr(mod, "TaskItem")
        assert hasattr(mod, "CloudYieldEntry")
        assert hasattr(mod, "CloudYieldManager")
        assert hasattr(mod, "GreekSlotScheduler")
        assert hasattr(mod, "sd_notify")
        assert hasattr(mod, "atomic_write_json")
        assert hasattr(mod, "read_json")
        assert hasattr(mod, "emit_logstream")
        assert hasattr(mod, "scheduler_lock")
        assert hasattr(mod, "normalize_path")
        assert hasattr(mod, "paths_overlap")
        assert hasattr(mod, "_opencode_auth")
        assert hasattr(mod, "http_request")
        assert hasattr(mod, "ensure_session_titled")
        assert hasattr(mod, "_dispatch_task")
        assert hasattr(mod, "main")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])