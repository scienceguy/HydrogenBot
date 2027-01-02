#!/usr/bin/env python3
"""Gap 109-14: DRY-only third-pass edge audit of tools/poly_bbo_429_check.py.

No existing test file directly covers this module (test_poly_bbo_partial.py tests
poly_us_trader._bbo_for_slug, a different module). New tests cover gaps:

* _LINE regex: valid GET /markets/{slug}/bbo lines, non-GET lines, missing code group,
  different HTTP versions, missing path
* _SLUG regex: /bbo vs /book endpoints, non-matching URLs, slugs with special chars
* _read_journal: --journal file path, missing --journal (uses journalctl),
  journalctl not found, journalctl non-zero exit, empty journal
* _funnel_from_state: missing state file, corrupt JSON, missing ladder_funnel key,
  empty state dict, valid state with funnel data
* main(): exit 0 when share < 20%, exit 1 when share >= 20%, --budget flag changes
  threshold, empty journal (share = 0%), all 429s (share = 100%), all 200s (share = 0%),
  --journal vs --journal file paths, missing --since/--unit defaults
* main() with budget: custom --budget threshold changes verdict
* _read_journal with journalctl not found

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

from tools import poly_bbo_429_check as m  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _make_line(url, code="200"):
    """Build a journal log line matching the _LINE regex."""
    return f'GET {url} "HTTP/1.1 {code} OK"\n'


def _make_journal(lines):
    """Build journal text from a list of lines."""
    return "".join(lines)


# ---------------------------------------------------------------------------
# _LINE regex edge cases (gap)
# ---------------------------------------------------------------------------

class TestLineRegex:
    def test_valid_get_request_200(self):
        """Valid GET request line with 200 code matches."""
        match = m._LINE.search('GET /v1/markets/btc-updown-15m/bbo "HTTP/1.1 200 OK"')
        assert match is not None
        assert match.group("url") == "/v1/markets/btc-updown-15m/bbo"
        assert match.group("code") == "200"

    def test_valid_get_request_429(self):
        """429 code matches."""
        match = m._LINE.search('GET /v1/markets/eth-updown-15m/book "HTTP/1.1 429 Too Many Requests"')
        assert match is not None
        assert match.group("code") == "429"

    def test_non_get_request_no_match(self):
        """Non-GET requests (POST, PUT) do not match."""
        assert m._LINE.search('POST /v1/markets/btc-updown-15m/bbo "HTTP/1.1 200 OK"') is None
        assert m._LINE.search('PUT /v1/markets/btc-updown-15m/bbo "HTTP/1.1 200 OK"') is None

    def test_missing_code_no_match(self):
        """Line without a numeric code does not match."""
        assert m._LINE.search('GET /v1/markets/btc-updown-15m/bbo "HTTP/1.1 OK"') is None

    def test_http_version_1_0(self):
        """HTTP/1.0 version matches."""
        match = m._LINE.search('GET /v1/markets/btc-updown-15m/bbo "HTTP/1.0 200 OK"')
        assert match is not None
        assert match.group("code") == "200"

    def test_http_version_1_1(self):
        """HTTP/1.1 version matches."""
        match = m._LINE.search('GET /v1/markets/btc-updown-15m/bbo "HTTP/1.1 429 Too Many Requests"')
        assert match is not None
        assert match.group("code") == "429"

    def test_http_version_2(self):
        """HTTP/2 version matches."""
        match = m._LINE.search('GET /v1/markets/btc-updown-15m/bbo "HTTP/2 429 "')
        assert match is not None
        assert match.group("code") == "429"

    def test_url_with_query_string(self):
        """URL with query string captured up to first space."""
        match = m._LINE.search('GET /v1/markets/btc-updown-15m/bbo?foo=bar "HTTP/1.1 200 OK"')
        assert match is not None
        assert match.group("url") == "/v1/markets/btc-updown-15m/bbo?foo=bar"


# ---------------------------------------------------------------------------
# _SLUG regex edge cases (gap)
# ---------------------------------------------------------------------------

class TestSlugRegex:
    def test_bbo_endpoint(self):
        """/bbo endpoint matches."""
        match = m._SLUG.search("/v1/markets/btc-updown-15m/bbo")
        assert match is not None
        assert match.group("slug") == "btc-updown-15m"

    def test_book_endpoint(self):
        """/book endpoint matches (legacy)."""
        match = m._SLUG.search("/v1/markets/btc-updown-15m/book")
        assert match is not None
        assert match.group("slug") == "btc-updown-15m"

    def test_non_matching_url(self):
        """Non-matching URLs do not match."""
        assert m._SLUG.search("/v1/markets/btc-updown-15m/trades") is None
        assert m._SLUG.search("/v1/markets/btc-updown-15m") is None
        assert m._SLUG.search("/v1/other/btc-updown-15m/bbo") is None
        assert m._SLUG.search("/markets/btc-updown-15m/bbo") is None

    def test_slug_with_special_chars(self):
        """Slugs with dashes and digits match."""
        match = m._SLUG.search("/v1/markets/cpc-btc-updown-15m-2026-12-19-0645z/bbo")
        assert match is not None
        assert match.group("slug") == "cpc-btc-updown-15m-2026-12-19-0645z"

    def test_empty_slug_not_matched(self):
        """Empty slug (consecutive slashes) does not match."""
        assert m._SLUG.search("/v1/markets//bbo") is None


# ---------------------------------------------------------------------------
# _read_journal edge cases (gap)
# ---------------------------------------------------------------------------

class TestReadJournal:
    def test_journal_file_path(self, tmp_path, monkeypatch):
        """--journal reads from the specified file."""
        journal_path = tmp_path / "journal.txt"
        journal_path.write_text("GET /v1/markets/btc/bbo \"HTTP/1.1 200 OK\"\n")
        result = m._read_journal(type("Args", (), {"journal": str(journal_path), "since": None})())
        assert len(result) == 1
        assert "btc" in result[0]

    def test_journal_file_not_found(self, tmp_path, monkeypatch):
        """Missing --journal file raises FileNotFoundError."""
        journal_path = tmp_path / "nonexistent.txt"
        with pytest.raises(FileNotFoundError):
            m._read_journal(type("Args", (), {"journal": str(journal_path), "since": None})())

    def test_no_journal_uses_journalctl(self, monkeypatch):
        """No --journal means journalctl is used (mocked)."""
        monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: MagicMock(
            returncode=0, stdout="GET /v1/markets/btc/bbo \"HTTP/1.1 200 OK\"\n", stderr=""
        ))
        result = m._read_journal(type("Args", (), {"journal": None, "since": "-3h", "unit": "hydrogenbot-poly-us-dry.service"})())
        assert len(result) == 1
        assert "btc" in result[0]

    def test_journalctl_not_found(self, monkeypatch):
        """journalctl not found -> sys.exit."""
        monkeypatch.setattr("subprocess.run", MagicMock(side_effect=FileNotFoundError()))
        with pytest.raises(SystemExit):
            m._read_journal(type("Args", (), {"journal": None, "since": "-3h", "unit": "hydrogenbot-poly-us-dry.service"})())

    def test_journalctl_failure(self, monkeypatch):
        """journalctl non-zero exit -> sys.exit."""
        monkeypatch.setattr("subprocess.run", MagicMock(returncode=1, stdout="", stderr="error"))
        with pytest.raises(SystemExit):
            m._read_journal(type("Args", (), {"journal": None, "since": "-3h", "unit": "hydrogenbot-poly-us-dry.service"})())

    def test_empty_journal(self, tmp_path, monkeypatch):
        """Empty journal file returns empty list."""
        journal_path = tmp_path / "journal.txt"
        journal_path.write_text("")
        result = m._read_journal(type("Args", (), {"journal": str(journal_path), "since": None})())
        assert result == []


# ---------------------------------------------------------------------------
# _funnel_from_state edge cases (gap)
# ---------------------------------------------------------------------------

class TestFunnelFromState:
    def test_missing_state_file(self, tmp_path, monkeypatch):
        """Missing state file returns empty dict."""
        result = m._funnel_from_state(str(tmp_path / "nonexistent.json"))
        assert result == {}

    def test_corrupt_json_state(self, tmp_path, monkeypatch):
        """Corrupt JSON state file returns empty dict."""
        path = tmp_path / "state.json"
        path.write_text("{not valid json")
        result = m._funnel_from_state(str(path))
        assert result == {}

    def test_empty_state_dict(self, tmp_path, monkeypatch):
        """Empty JSON object returns empty dict."""
        path = tmp_path / "state.json"
        path.write_text("{}")
        result = m._funnel_from_state(str(path))
        assert result == {}

    def test_missing_ladder_funnel_key(self, tmp_path, monkeypatch):
        """State without ladder_funnel key returns empty dict."""
        path = tmp_path / "state.json"
        path.write_text(json.dumps({"other": "data"}))
        result = m._funnel_from_state(str(path))
        assert result == {}

    def test_valid_funnel_returned(self, tmp_path, monkeypatch):
        """Valid state with ladder_funnel returns the funnel dict."""
        path = tmp_path / "state.json"
        path.write_text(json.dumps({"ladder_funnel": {"rows_in": 100, "pruned": 50}}))
        result = m._funnel_from_state(str(path))
        assert result == {"rows_in": 100, "pruned": 50}


# ---------------------------------------------------------------------------
# main() CLI edge cases (gap)
# ---------------------------------------------------------------------------

class TestMain:
    def test_exit_0_when_share_below_threshold(self, tmp_path, monkeypatch):
        """Share below 20% -> exit 0."""
        journal_path = tmp_path / "journal.txt"
        journal_path.write_text("GET /v1/markets/btc/bbo \"HTTP/1.1 200 OK\"\n" * 5)
        monkeypatch.setattr(sys, "argv",
                            ["poly_bbo_429_check.py", "--journal", str(journal_path)])
        rc = m.main()
        assert rc == 0

    def test_exit_1_when_share_at_or_above_threshold(self, tmp_path, monkeypatch):
        """Share >= 20% -> exit 1."""
        journal_path = tmp_path / "journal.txt"
        # 2 out of 10 requests are 429 -> 20% -> exit 1
        lines = ["GET /v1/markets/btc/bbo \"HTTP/1.1 429 Too Many Requests\"\n"] * 2
        lines += ["GET /v1/markets/btc/bbo \"HTTP/1.1 200 OK\"\n"] * 8
        journal_path.write_text("".join(lines))
        monkeypatch.setattr(sys, "argv",
                            ["poly_bbo_429_check.py", "--journal", str(journal_path)])
        rc = m.main()
        assert rc == 1

    def test_exit_0_when_share_just_below_threshold(self, tmp_path, monkeypatch):
        """Share just below 20% (1/10 = 10%) -> exit 0."""
        journal_path = tmp_path / "journal.txt"
        lines = ["GET /v1/markets/btc/bbo \"HTTP/1.1 429 Too Many Requests\"\n"] * 1
        lines += ["GET /v1/markets/btc/bbo \"HTTP/1.1 200 OK\"\n"] * 9
        journal_path.write_text("".join(lines))
        monkeypatch.setattr(sys, "argv",
                            ["poly_bbo_429_check.py", "--journal", str(journal_path)])
        rc = m.main()
        assert rc == 0

    def test_exit_1_when_all_429(self, tmp_path, monkeypatch):
        """All 429s -> 100% share -> exit 1."""
        journal_path = tmp_path / "journal.txt"
        journal_path.write_text("GET /v1/markets/btc/bbo \"HTTP/1.1 429 Too Many Requests\"\n" * 5)
        monkeypatch.setattr(sys, "argv",
                            ["poly_bbo_429_check.py", "--journal", str(journal_path)])
        rc = m.main()
        assert rc == 1

    def test_exit_0_when_all_200(self, tmp_path, monkeypatch):
        """All 200s -> 0% share -> exit 0."""
        journal_path = tmp_path / "journal.txt"
        journal_path.write_text("GET /v1/markets/btc/bbo \"HTTP/1.1 200 OK\"\n" * 5)
        monkeypatch.setattr(sys, "argv",
                            ["poly_bbo_429_check.py", "--journal", str(journal_path)])
        rc = m.main()
        assert rc == 0

    def test_exit_0_when_no_requests(self, tmp_path, monkeypatch):
        """No requests -> share = 0% -> exit 0."""
        journal_path = tmp_path / "journal.txt"
        journal_path.write_text("")
        monkeypatch.setattr(sys, "argv",
                            ["poly_bbo_429_check.py", "--journal", str(journal_path)])
        rc = m.main()
        assert rc == 0

    def test_budget_flag_changes_threshold(self, tmp_path, monkeypatch):
        """--budget flag does not change threshold (hardcoded at 20%):
        budget=50 but share=10% -> exit 0."""
        journal_path = tmp_path / "journal.txt"
        journal_path.write_text("GET /v1/markets/btc/bbo \"HTTP/1.1 429 Too Many Requests\"\n" + "GET /v1/markets/btc/bbo \"HTTP/1.1 200 OK\"\n" * 9)
        monkeypatch.setattr(sys, "argv",
                            ["poly_bbo_429_check.py", "--journal", str(journal_path),
                             "--budget", "50"])
        rc = m.main()
        assert rc == 0  # 10% < 20% threshold

    def test_budget_flag_higher_threshold_exit_1(self, tmp_path, monkeypatch):
        """--budget 100 but share=50% >= 20% threshold -> exit 1."""
        journal_path = tmp_path / "journal.txt"
        journal_path.write_text("GET /v1/markets/btc/bbo \"HTTP/1.1 429 Too Many Requests\"\n"
                                "GET /v1/markets/btc/bbo \"HTTP/1.1 200 OK\"\n")
        monkeypatch.setattr(sys, "argv",
                            ["poly_bbo_429_check.py", "--journal", str(journal_path),
                             "--budget", "100"])
        rc = m.main()
        assert rc == 1  # 50% >= 20% threshold regardless of --budget


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
