"""Tests for scripts/hf_download_direct.py (GAP59-11).

Verifies hf_download_direct: list_files, dl skip/download/retry, main orchestration,
pure/mocked fixtures, boundaries, malformed/empty input.
Target scope: scripts/hf_download_direct.py.

Pure fixtures, no live network/keys/services.
"""
import os
import sys
import requests
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import hf_download_direct as hd


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

MOCK_SIBLINGS = {
    "siblings": [
        {"rfilename": "data/KXBTC15M/2026-12-01/file1.parquet"},
        {"rfilename": "data/KXBTC15M/2026-12-01/file2.parquet"},
        {"rfilename": "README.md"},  # not parquet -> excluded
        {"rfilename": "data/KXBTC15M/2026-12-02/file3.parquet"},
    ]
}

EMPTY_SIBLINGS = {"siblings": []}

NO_SIBLINGS_KEY = {}


# ---------------------------------------------------------------------------
# list_files tests
# ---------------------------------------------------------------------------

class TestListFiles:
    def test_list_files_returns_parquet_only(self):
        with patch("hf_download_direct.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.json.return_value = MOCK_SIBLINGS
            mock_resp.raise_for_status.return_value = None
            mock_get.return_value = mock_resp
            result = hd.list_files()
        assert result == [
            "data/KXBTC15M/2026-12-01/file1.parquet",
            "data/KXBTC15M/2026-12-01/file2.parquet",
            "data/KXBTC15M/2026-12-02/file3.parquet",
        ]

    def test_list_files_empty_when_no_parquet(self):
        with patch("hf_download_direct.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"siblings": [{"rfilename": "README.md"}]}
            mock_resp.raise_for_status.return_value = None
            mock_get.return_value = mock_resp
            result = hd.list_files()
        assert result == []

    def test_list_files_empty_siblings(self):
        with patch("hf_download_direct.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.json.return_value = EMPTY_SIBLINGS
            mock_resp.raise_for_status.return_value = None
            mock_get.return_value = mock_resp
            result = hd.list_files()
        assert result == []

    def test_list_files_uses_correct_url(self):
        with patch("hf_download_direct.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.json.return_value = EMPTY_SIBLINGS
            mock_resp.raise_for_status.return_value = None
            mock_get.return_value = mock_resp
            hd.list_files()
        mock_get.assert_called_once_with(
            "https://huggingface.co/api/datasets/papylove/kalshi-15m-data",
            timeout=60,
        )

    def test_list_files_raise_for_status_propagates(self):
        with patch("hf_download_direct.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.raise_for_status.side_effect = Exception("HTTP 404")
            mock_get.return_value = mock_resp
            with pytest.raises(Exception):
                hd.list_files()


# ---------------------------------------------------------------------------
# dl tests
# ---------------------------------------------------------------------------

class TestDl:
    def test_dl_skips_existing_nonempty_file(self, tmp_path):
        dest_patch = tmp_path / "dest"
        out_dir = dest_patch / "data" / "KXBTC15M" / "2026-12-01"
        out_dir.mkdir(parents=True)
        out_file = out_dir / "file1.parquet"
        out_file.write_bytes(b"x" * 1000)
        rel = "data/KXBTC15M/2026-12-01/file1.parquet"
        with patch.object(hd, "DEST", str(dest_patch)):
            result = hd.dl(rel)
        assert result[1] == "skip"
        assert result[2] == 1000

    def test_dl_downloads_new_file(self, tmp_path):
        dest_patch = tmp_path / "dest"
        dest_patch.mkdir(parents=True)
        with patch.object(hd, "DEST", str(dest_patch)), \
             patch("hf_download_direct.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.iter_content.return_value = [b"chunk1", b"chunk2"]
            mock_resp.raise_for_status.return_value = None
            mock_get.return_value = mock_resp
            rel = "data/KXBTC15M/2026-12-01/file1.parquet"
            result = hd.dl(rel)
        assert result[1] == "ok"
        assert result[2] > 0
        out = dest_patch / rel
        assert out.exists()
        assert out.read_bytes() == b"chunk1chunk2"

    def test_dl_retries_on_exception_then_succeeds(self, tmp_path):
        dest_patch = tmp_path / "dest"
        dest_patch.mkdir(parents=True)
        call_count = 0

        def fake_iter_content(chunk_size=1 << 20):
            return iter([b"data"])

        class FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def iter_content(self, chunk_size=1 << 20):
                return fake_iter_content(chunk_size)
            def raise_for_status(self):
                pass

        def fake_get(url, stream=True, timeout=120):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise requests.exceptions.ConnectionError("boom")
            return FakeResp()

        with patch.object(hd, "DEST", str(dest_patch)), \
             patch("hf_download_direct.requests.get", side_effect=fake_get):
            rel = "data/KXBTC15M/2026-12-01/file1.parquet"
            result = hd.dl(rel)
        assert result[1] == "ok"
        assert call_count == 3

    def test_dl_returns_err_after_3_attempts(self, tmp_path):
        dest_patch = tmp_path / "dest"
        dest_patch.mkdir(parents=True)
        import requests
        with patch.object(hd, "DEST", str(dest_patch)), \
             patch("hf_download_direct.requests.get",
                   side_effect=requests.exceptions.ConnectionError("boom")):
            rel = "data/KXBTC15M/2026-12-01/file1.parquet"
            result = hd.dl(rel)
        assert result[1].startswith("ERR")
        assert result[2] == 0

    def test_dl_creates_parent_dirs(self, tmp_path):
        dest_patch = tmp_path / "dest"
        with patch.object(hd, "DEST", str(dest_patch)), \
             patch("hf_download_direct.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.iter_content.return_value = [b"data"]
            mock_resp.raise_for_status.return_value = None
            mock_get.return_value = mock_resp
            rel = "deep/nested/dir/file.parquet"
            hd.dl(rel)
        assert (dest_patch / rel).exists()

    def test_dl_empty_content_returns_ok_size_zero(self, tmp_path):
        dest_patch = tmp_path / "dest"
        dest_patch.mkdir(parents=True)
        with patch.object(hd, "DEST", str(dest_patch)), \
             patch("hf_download_direct.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.iter_content.return_value = []
            mock_resp.raise_for_status.return_value = None
            mock_get.return_value = mock_resp
            rel = "data/KXBTC15M/2026-12-01/empty.parquet"
            result = hd.dl(rel)
        assert result[1] == "ok"
        assert result[2] == 0


# ---------------------------------------------------------------------------
# main tests
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_prints_counts(self, capsys):
        files = ["a.parquet", "b.parquet"]
        with patch.object(hd, "list_files", return_value=files), \
             patch.object(hd, "dl", side_effect=[
                 ("a.parquet", "ok", 100),
                 ("b.parquet", "ok", 200),
             ]):
            hd.main()
        captured = capsys.readouterr()
        assert "files: 2" in captured.out
        assert "DONE ok=2 errs=0" in captured.out

    def test_main_counts_errors(self, capsys):
        files = ["a.parquet", "b.parquet"]
        with patch.object(hd, "list_files", return_value=files), \
             patch.object(hd, "dl", side_effect=[
                 ("a.parquet", "ok", 100),
                 ("b.parquet", "ERR network down", 0),
             ]):
            hd.main()
        captured = capsys.readouterr()
        assert "FAIL b.parquet: ERR network down" in captured.out
        assert "DONE ok=1 errs=1" in captured.out

    def test_main_empty_files(self, capsys):
        with patch.object(hd, "list_files", return_value=[]), \
             patch.object(hd, "dl") as mock_dl:
            hd.main()
        captured = capsys.readouterr()
        assert "files: 0" in captured.out
        assert "DONE ok=0 errs=0" in captured.out
        mock_dl.assert_not_called()

    def test_main_progress_printed_every_25(self, capsys):
        files = [f"f{i}.parquet" for i in range(50)]
        with patch.object(hd, "list_files", return_value=files), \
             patch.object(hd, "dl", return_value=("f", "ok", 100)):
            hd.main()
        captured = capsys.readouterr()
        assert "progress 25/50" in captured.out
        assert "progress 50/50" in captured.out


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
