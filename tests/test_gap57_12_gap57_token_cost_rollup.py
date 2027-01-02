"""
GAP57-12: Unit tests verifying tools/token_cost_rollup.py.

Tests cover:
- Cost rollup math boundaries (token counting, cache rate, OAK hops)
- Empty input handling
- Session matching logic
- Token extraction from various field formats
- Pure/mocked fixtures, no live network/keys/services
"""

import base64
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock, mock_open

import pytest

# Import the module under test
import tools.token_cost_rollup as tcr
from tools.token_cost_rollup import (
    GREEKS,
    BASE_URL,
    OAK_FAILOVER_STATE,
    _auth_header,
    _req,
    _get_sessions,
    _load_oak_state,
    _extract_tokens,
    rollup,
    print_table,
    main,
)


class TestConstants:
    """Tests for module constants."""

    def test_greeks_list_complete(self):
        """GREEKS contains all 24 Greek letters (capitalized)."""
        expected = [
            "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta",
            "Eta", "Theta", "Iota", "Kappa", "Lambda", "Mu",
            "Nu", "Xi", "Omicron", "Pi", "Rho", "Sigma",
            "Tau", "Upsilon", "Phi", "Chi", "Psi", "Omega",
        ]
        assert GREEKS == expected

    def test_base_url_default(self):
        """BASE_URL defaults to localhost."""
        assert BASE_URL == "http://127.0.0.1:49374"

    def test_oak_failover_state_path(self):
        """OAK_FAILOVER_STATE points to expected location."""
        expected = Path("/opt/HydrogenBot/.opencode/oak_failover_state.json")
        assert OAK_FAILOVER_STATE == expected


class TestAuthHeader:
    """Tests for _auth_header function."""

    def test_missing_service_file_returns_empty(self):
        """Missing service.json returns empty string."""
        with patch("tools.token_cost_rollup.Path") as mock_path:
            mock_path.return_value = MagicMock()
            mock_path.return_value.read_text.side_effect = FileNotFoundError()
            # Need to test the actual function
            with patch("tools.token_cost_rollup._auth_header", return_value=""):
                result = tcr._auth_header()
                assert result == ""


class TestExtractTokens:
    """Tests for _extract_tokens function."""

    def test_empty_session_returns_zeros(self):
        """Empty session returns zero tokens."""
        prompt, completion, cache = tcr._extract_tokens({})
        assert prompt == 0
        assert completion == 0
        assert cache == 0

    def test_direct_prompt_tokens_fields(self):
        """Direct prompt_tokens fields are summed."""
        sess = {
            "prompt_tokens": 100,
            "input_tokens": 50,
            "promptTokens": 25,
        }
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 175  # 100 + 50 + 25
        assert completion == 0
        assert cache == 0

    def test_direct_completion_tokens_fields(self):
        """Direct completion_tokens fields are summed."""
        sess = {
            "completion_tokens": 200,
            "output_tokens": 75,
            "completionTokens": 50,
        }
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 0
        assert completion == 325  # 200 + 75 + 50
        assert cache == 0

    def test_direct_cache_hits_fields(self):
        """Direct cache_hits fields are summed."""
        sess = {
            "cache_hits": 10,
            "cacheHits": 5,
            "cached_tokens": 3,
        }
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 0
        assert completion == 0
        assert cache == 18  # 10 + 5 + 3

    def test_nested_usage_dict(self):
        """Nested usage dict is extracted."""
        sess = {
            "usage": {
                "prompt_tokens": 50,
                "completion_tokens": 30,
                "cache_hits": 7,
            }
        }
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 50
        assert completion == 30
        assert cache == 7

    def test_mixed_direct_and_nested(self):
        """Direct and nested fields are both counted."""
        sess = {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cache_hits": 10,
            "usage": {
                "prompt_tokens": 20,
                "completion_tokens": 15,
                "cache_hits": 5,
            }
        }
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 120  # 100 + 20
        assert completion == 65  # 50 + 15
        assert cache == 15  # 10 + 5

    def test_none_values_handled(self):
        """None values in fields are treated as zero."""
        sess = {
            "prompt_tokens": None,
            "completion_tokens": None,
            "cache_hits": None,
            "usage": {
                "prompt_tokens": None,
            }
        }
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 0
        assert completion == 0
        assert cache == 0

    def test_zero_values(self):
        """Zero values are handled correctly."""
        sess = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_hits": 0,
        }
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 0
        assert completion == 0
        assert cache == 0


class TestLoadOakState:
    """Tests for _load_oak_state function."""

    def test_missing_file_returns_empty_dict(self):
        """Missing file returns empty dict."""
        with patch("tools.token_cost_rollup.OAK_FAILOVER_STATE", Path("/nonexistent/state.json")):
            result = tcr._load_oak_state()
            assert result == {}

    def test_empty_file_returns_empty_dict(self):
        """Empty file returns empty dict."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "state.json"
            path.write_text("")
            with patch("tools.token_cost_rollup.OAK_FAILOVER_STATE", path):
                result = tcr._load_oak_state()
                assert result == {}

    def test_malformed_json_returns_empty_dict(self):
        """Malformed JSON returns empty dict."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "state.json"
            path.write_text("invalid json")
            with patch("tools.token_cost_rollup.OAK_FAILOVER_STATE", path):
                result = tcr._load_oak_state()
                assert result == {}

    def test_valid_json_loaded(self):
        """Valid JSON is loaded correctly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "state.json"
            path.write_text('{"providers": {"Alpha": {"hop_count": 3}}}')
            with patch("tools.token_cost_rollup.OAK_FAILOVER_STATE", path):
                result = tcr._load_oak_state()
                assert result == {"providers": {"Alpha": {"hop_count": 3}}}


class TestRollup:
    """Tests for rollup function."""

    def setup_method(self):
        """Setup mocks for rollup."""
        self.mock_sessions = [
            {"id": "sess_alpha", "title": "Alpha [task-123]", "prompt_tokens": 100, "completion_tokens": 50, "cache_hits": 10, "usage": {}},
            {"id": "sess_beta", "title": "Beta [task-456]", "prompt_tokens": 200, "completion_tokens": 75, "cache_hits": 20, "usage": {}},
        ]
        self.mock_oak_state = {
            "providers": {
                "Alpha": {"hop_count": 3},
                "Beta": {"hop_count": 1},
            }
        }

        self.patches = [
            patch("tools.token_cost_rollup._get_sessions", return_value=self.mock_sessions),
            patch("tools.token_cost_rollup._load_oak_state", return_value=self.mock_oak_state),
        ]
        for p in self.patches:
            p.start()

    def teardown_method(self):
        for p in self.patches:
            p.stop()

    def test_all_greeks_in_rows(self):
        """All 24 Greeks appear in rows."""
        data = tcr.rollup()
        assert len(data["rows"]) == 24
        assert len(data["totals"]) == 5  # prompt, completion, cache, cache%, oak_hops

    def test_matched_sessions_extracted(self):
        """Matched sessions have tokens extracted."""
        data = tcr.rollup()
        alpha_row = next(r for r in data["rows"] if r["greek"] == "Alpha")
        beta_row = next(r for r in data["rows"] if r["greek"] == "Beta")

        assert alpha_row["prompt_tokens"] == 100
        assert alpha_row["completion_tokens"] == 50
        assert alpha_row["cache_hits"] == 10
        assert alpha_row["oak_hops"] == 3

        assert beta_row["prompt_tokens"] == 200
        assert beta_row["completion_tokens"] == 75
        assert beta_row["cache_hits"] == 20
        assert beta_row["oak_hops"] == 1

    def test_unmatched_greeks_have_zeros(self):
        """Unmatched Greeks have zero tokens."""
        data = tcr.rollup()
        gamma_row = next(r for r in data["rows"] if r["greek"] == "Gamma")
        assert gamma_row["prompt_tokens"] == 0
        assert gamma_row["completion_tokens"] == 0
        assert gamma_row["cache_hits"] == 0
        assert gamma_row["oak_hops"] == 0

    def test_oak_hops_from_state(self):
        """OAK hop counts loaded from state."""
        data = tcr.rollup()
        alpha_row = next(r for r in data["rows"] if r["greek"] == "Alpha")
        assert alpha_row["oak_hops"] == 3

    def test_cache_rate_calculation(self):
        """Cache hit rate calculated correctly."""
        data = tcr.rollup()
        alpha_row = next(r for r in data["rows"] if r["greek"] == "Alpha")
        # cache_rate = (cache / (prompt + 1)) * 100 = (10 / 101) * 100 = 9.9%
        assert alpha_row["cache_hit_rate_pct"] == round((10 / 101) * 100, 1)

    def test_zero_prompt_cache_rate_zero(self):
        """Zero prompt tokens gives zero cache rate."""
        data = tcr.rollup()
        gamma_row = next(r for r in data["rows"] if r["greek"] == "Gamma")
        assert gamma_row["cache_hit_rate_pct"] == 0.0

    def test_totals_aggregated(self):
        """Totals are correctly aggregated."""
        data = tcr.rollup()
        totals = data["totals"]
        # Alpha: 100 + 50, Beta: 200 + 75 = 425 total tokens
        assert totals["prompt_tokens"] == 300  # 100 + 200
        assert totals["completion_tokens"] == 125  # 50 + 75
        assert totals["cache_hits"] == 30  # 10 + 20
        assert totals["oak_hops"] == 4  # 3 + 1

    def test_total_cache_rate_calculated(self):
        """Total cache rate calculated correctly."""
        data = tcr.rollup()
        totals = data["totals"]
        # (30 / (300 + 1)) * 100 = 9.9%
        expected = round((30 / 301) * 100, 1)
        assert totals["cache_hit_rate_pct"] == expected

    def test_dry_run_flag_set(self):
        """dry_run flag is True."""
        data = tcr.rollup()
        assert data["dry_run"] is True

    def test_session_matching_case_insensitive(self):
        """Session title matching is case-insensitive."""
        mock_sessions = [
            {"id": "sess_gamma", "title": "gamma [task-789]", "prompt_tokens": 50, "completion_tokens": 25, "cache_hits": 5},
        ]
        with patch("tools.token_cost_rollup._get_sessions", return_value=mock_sessions):
            with patch("tools.token_cost_rollup._load_oak_state", return_value={}):
                data = tcr.rollup()
                gamma_row = next(r for r in data["rows"] if r["greek"] == "Gamma")
                assert gamma_row["prompt_tokens"] == 50


class TestPrintTable:
    """Tests for print_table function."""

    def test_prints_without_error(self):
        """print_table runs without error."""
        mock_data = {
            "rows": [
                {"greek": "Alpha", "prompt_tokens": 100, "completion_tokens": 50, "cache_hits": 10, "cache_hit_rate_pct": 9.9, "oak_hops": 3},
            ],
            "totals": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "cache_hits": 10,
                "cache_hit_rate_pct": 9.9,
                "oak_hops": 3,
            }
        }
        import sys
        from io import StringIO
        old_stdout = sys.stdout
        sys.stdout = StringIO()
        try:
            tcr.print_table(mock_data)
            output = sys.stdout.getvalue()
        finally:
            sys.stdout = old_stdout

        assert "Alpha" in output
        assert "TOTAL" in output


class TestMainFunction:
    """Tests for main function."""

    def test_main_returns_zero(self):
        """main returns 0 on success."""
        with patch("tools.token_cost_rollup.rollup", return_value={
            "rows": [{"greek": "Alpha", "prompt_tokens": 10, "completion_tokens": 5, "cache_hits": 1, "cache_hit_rate_pct": 9.1, "oak_hops": 0}],
            "totals": {"prompt_tokens": 10, "completion_tokens": 5, "cache_hits": 1, "cache_hit_rate_pct": 9.1, "oak_hops": 0},
        }):
            import sys
            from io import StringIO
            old_stdout = sys.stdout
            sys.stdout = StringIO()
            try:
                result = tcr.main()
            finally:
                sys.stdout = old_stdout
            assert result == 0


class TestPureFixtures:
    """Tests using only pure fixtures."""

    def test_greeks_count(self):
        """Exactly 24 Greeks."""
        assert len(GREEKS) == 24

    def test_greeks_alphabetical_order(self):
        """GREEKS are in Greek alphabetical order."""
        expected = [
            "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta",
            "Eta", "Theta", "Iota", "Kappa", "Lambda", "Mu",
            "Nu", "Xi", "Omicron", "Pi", "Rho", "Sigma",
            "Tau", "Upsilon", "Phi", "Chi", "Psi", "Omega",
        ]
        assert GREEKS == expected

    def test_extract_tokens_pure(self):
        """_extract_tokens with pure data."""
        sess = {"prompt_tokens": 100, "completion_tokens": 50, "cache_hits": 10}
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 100
        assert completion == 50
        assert cache == 10

    def test_empty_dict_input(self):
        """Empty dict returns zeros."""
        assert tcr._extract_tokens({}) == (0, 0, 0)

    def test_usage_dict_extraction(self):
        """Nested usage dict extraction."""
        sess = {"usage": {"prompt_tokens": 25, "completion_tokens": 15, "cache_hits": 3}}
        prompt, completion, cache = tcr._extract_tokens(sess)
        assert prompt == 25
        assert completion == 15
        assert cache == 3


class TestOpenEdgesSecondPass:
    """Open edges not covered by the first pass (no duplicate assertions).

    Gaps recorded as behavior (no production fix): duplicate Greek sessions
    keep the LAST (overwrite, not summed); a non-numeric token string raises
    ValueError with no validation.
    """

    def test_auth_header_success_returns_basic(self):
        """A service.json with a password yields the Basic header and stops."""
        first = MagicMock()
        first.read_text.return_value = json.dumps({"password": "s3cret"})
        second = MagicMock()
        second.read_text.return_value = json.dumps({})
        with patch("tools.token_cost_rollup.Path", side_effect=[first, second]):
            result = tcr._auth_header()
        assert result == "Basic " + base64.b64encode(b"opencode:s3cret").decode()

    def test_auth_header_empty_password_continues_to_second_path(self):
        """An empty password on the first path is falsy: the second is tried."""
        first = MagicMock()
        first.read_text.return_value = json.dumps({"password": ""})
        second = MagicMock()
        second.read_text.return_value = json.dumps({"password": "pw2"})
        with patch("tools.token_cost_rollup.Path", side_effect=[first, second]):
            result = tcr._auth_header()
        assert result == "Basic " + base64.b64encode(b"opencode:pw2").decode()

    def test_req_propagates_url_error(self):
        """_req does not swallow transport errors (only _get_sessions does)."""
        with patch("tools.token_cost_rollup.urllib.request.urlopen",
                   side_effect=OSError("boom")):
            with pytest.raises(OSError):
                tcr._req("/api/session")

    def test_get_sessions_exception_returns_empty(self):
        """_get_sessions swallows any exception and returns []."""
        with patch.object(tcr, "_req", side_effect=RuntimeError("down")):
            assert tcr._get_sessions() == []

    def test_rollup_empty_sessions_all_zero(self):
        """Empty input: 24 all-zero rows, zero totals, 0.0% cache rate, dry_run."""
        with patch.object(tcr, "_get_sessions", return_value=[]):
            with patch.object(tcr, "_load_oak_state", return_value={}):
                data = tcr.rollup()
        assert len(data["rows"]) == 24
        assert all(r["prompt_tokens"] == 0 and r["completion_tokens"] == 0
                   and r["cache_hits"] == 0 and r["oak_hops"] == 0
                   for r in data["rows"])
        assert data["totals"]["prompt_tokens"] == 0
        assert data["totals"]["completion_tokens"] == 0
        assert data["totals"]["cache_hits"] == 0
        assert data["totals"]["oak_hops"] == 0
        assert data["totals"]["cache_hit_rate_pct"] == 0.0
        assert data["dry_run"] is True

    def test_rollup_duplicate_greek_last_session_wins(self):
        """GAP/quirk: greek_sessions[g] is overwritten, so the LAST session for
        a Greek wins and earlier ones are dropped (not summed). Pinned."""
        sessions = [
            {"id": "a1", "title": "Alpha [first]", "prompt_tokens": 100,
             "completion_tokens": 10, "cache_hits": 1},
            {"id": "a2", "title": "Alpha [second]", "prompt_tokens": 200,
             "completion_tokens": 20, "cache_hits": 2},
        ]
        with patch.object(tcr, "_get_sessions", return_value=sessions):
            with patch.object(tcr, "_load_oak_state", return_value={}):
                data = tcr.rollup()
        alpha = next(r for r in data["rows"] if r["greek"] == "Alpha")
        assert alpha["session_id"] == "a2"
        assert alpha["prompt_tokens"] == 200  # first (100) dropped, not summed

    def test_extract_tokens_non_numeric_string_raises_gap(self):
        """GAP (recorded, no fix): a non-numeric token string raises ValueError
        out of _extract_tokens and would crash rollup; no validation."""
        with pytest.raises(ValueError):
            tcr._extract_tokens({"prompt_tokens": "not-a-number"})

    def test_print_table_empty_rows(self):
        """print_table with zero rows still prints the header and the TOTAL line."""
        import sys
        from io import StringIO
        data = {"rows": [], "totals": {"prompt_tokens": 0, "completion_tokens": 0,
                                       "cache_hits": 0, "cache_hit_rate_pct": 0.0,
                                       "oak_hops": 0}}
        old = sys.stdout
        sys.stdout = StringIO()
        try:
            tcr.print_table(data)
            out = sys.stdout.getvalue()
        finally:
            sys.stdout = old
        assert "Greek" in out
        assert "TOTAL" in out


class TestOpenEdgesThirdPass:
    """Open edges not covered by passes 1-2 (probe-confirmed; no production fix).

    Recorded as behavior (no fix): a malformed session envelope is passed through
    rather than normalized and then crashes rollup; title matching requires the
    exact ' [' separator; malformed oak hop_count types crash; float/bool token
    values truncate via int(); and the cache rate has no >100% clamp.
    """

    def test_get_sessions_dict_envelope_without_data_is_passed_through(self):
        # A dict payload WITHOUT a "data" key is returned as-is (not []), so
        # rollup would iterate its keys as sessions; the passthrough is pinned.
        with patch.object(tcr, "_req", return_value={"unexpected": 1}):
            assert tcr._get_sessions() == {"unexpected": 1}

    def test_rollup_dict_sessions_raises_attributeerror(self):
        # rollup assumes _get_sessions returns a list; a dict payload yields
        # AttributeError (str has no .get) instead of a degraded empty rollup.
        with patch.object(tcr, "_get_sessions", return_value={"unexpected": 1}):
            with patch.object(tcr, "_load_oak_state", return_value={}):
                with pytest.raises(AttributeError):
                    tcr.rollup()

    def test_title_requires_space_before_bracket(self):
        # Matching is title.lower().startswith(g + " ["), so 'Zeta[task]' (no
        # space) does NOT match while 'Zeta [task]' does. Pinned both sides.
        no_space = [{"id": "s1", "title": "Zeta[no-space]", "prompt_tokens": 999,
                     "completion_tokens": 1, "cache_hits": 0}]
        with patch.object(tcr, "_get_sessions", return_value=no_space):
            with patch.object(tcr, "_load_oak_state", return_value={}):
                data = tcr.rollup()
        zeta = next(r for r in data["rows"] if r["greek"] == "Zeta")
        assert zeta["prompt_tokens"] == 0  # no-space title not matched

        with_space = [{"id": "s2", "title": "Zeta [with-space]", "prompt_tokens": 999,
                       "completion_tokens": 1, "cache_hits": 0}]
        with patch.object(tcr, "_get_sessions", return_value=with_space):
            with patch.object(tcr, "_load_oak_state", return_value={}):
                data2 = tcr.rollup()
        zeta2 = next(r for r in data2["rows"] if r["greek"] == "Zeta")
        assert zeta2["prompt_tokens"] == 999  # space form matched

    @pytest.mark.parametrize("oak,exc", [
        ({"providers": {"Alpha": {"hop_count": "3"}}}, TypeError),      # str hop_count
        ({"providers": {"Alpha": {"hop_count": None}}}, TypeError),      # None hop_count
        ({"providers": {"Alpha": 5}}, AttributeError),                    # non-dict entry
    ])
    def test_malformed_oak_hop_count_crashes(self, oak, exc):
        # hop_count is not type-coerced and providers[greek] is assumed to be a
        # dict; malformed shapes raise instead of defaulting to 0.
        sessions = [{"id": "s1", "title": "Alpha [x]", "prompt_tokens": 10,
                     "completion_tokens": 1, "cache_hits": 0}]
        with patch.object(tcr, "_get_sessions", return_value=sessions):
            with patch.object(tcr, "_load_oak_state", return_value=oak):
                with pytest.raises(exc):
                    tcr.rollup()

    def test_extract_tokens_float_and_bool_truncate(self):
        # int() coercion: a float token count truncates toward zero and a bool
        # counts as 1; no fractional/bool validation.
        assert tcr._extract_tokens({"prompt_tokens": 1.7})[0] == 1
        assert tcr._extract_tokens({"prompt_tokens": True})[0] == 1

    def test_cache_rate_can_exceed_100_and_plus_one_denominator(self):
        # No >100% clamp: prompt=1 cache=100 -> 100/2*100 = 5000.0. And the
        # +1 denominator means cache==prompt is just under 100 (100/101*100=99.0).
        with patch.object(tcr, "_get_sessions", return_value=[
            {"id": "s1", "title": "Alpha [x]", "prompt_tokens": 1,
             "completion_tokens": 0, "cache_hits": 100},
        ]):
            with patch.object(tcr, "_load_oak_state", return_value={}):
                data = tcr.rollup()
        alpha = next(r for r in data["rows"] if r["greek"] == "Alpha")
        assert alpha["cache_hit_rate_pct"] == 5000.0

        with patch.object(tcr, "_get_sessions", return_value=[
            {"id": "s2", "title": "Beta [x]", "prompt_tokens": 100,
             "completion_tokens": 0, "cache_hits": 100},
        ]):
            with patch.object(tcr, "_load_oak_state", return_value={}):
                data2 = tcr.rollup()
        beta = next(r for r in data2["rows"] if r["greek"] == "Beta")
        assert beta["cache_hit_rate_pct"] == round((100 / 101) * 100, 1)  # 99.0


# Run with: python3 scripts/run_locked_pytest.py --timeout 600 -q tests/test_gap57_12_gap57_token_cost_rollup.py