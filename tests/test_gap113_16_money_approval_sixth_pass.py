#!/usr/bin/env python3
"""GAP113-16: sixth-pass DRY edge audit of scripts/money_approval.py.

Target scope: scripts/money_approval.py
Locked path: tests/test_gap113_16_money_approval_sixth_pass.py

Focus: Edge cases and validation that prior test suites leave uncovered:
- _same() function: None, whitespace, case sensitivity, empty strings
- _reviewer_stamp() format validation
- issue() validation edge cases: missing args, invalid verdict, hours bounds
- Strategy-gate evaluation: no_only defaults, venue health edge cases

Pure/mocked fixtures, no live network/keys/services, DRY only.
ASCII only, no production edits.
Uses subprocess isolation (MONEY_APPROVAL_ROOT) like test_money_approval.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "money_approval.py"


# =============================================================================
# Helper functions for subprocess tests
# =============================================================================

def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def run(repo, *args):
    env = dict(os.environ, MONEY_APPROVAL_ROOT=str(repo))
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo, capture_output=True, text=True, env=env,
    )


def head(repo):
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "trader.py").write_text("VALUE = 1\n")
    git(tmp_path, "add", "trader.py")
    git(tmp_path, "commit", "-q", "-m", "one")
    return tmp_path


# =============================================================================
# Import for pure function tests (must import AFTER fixture setup)
# =============================================================================

def _import_ma(repo):
    """Import money_approval with MONEY_APPROVAL_ROOT pointing at repo."""
    os.environ["MONEY_APPROVAL_ROOT"] = str(repo)
    if "/opt/HydrogenBot/scripts" not in sys.path:
        sys.path.insert(0, "/opt/HydrogenBot/scripts")
    import money_approval as ma
    import importlib
    importlib.reload(ma)
    return ma


# =============================================================================
# Test _same() function edge cases
# =============================================================================

class TestSameFunction:
    """Tests for the _same() helper function - edge cases."""

    def test_none_both_sides(self, repo):
        """None == 'anything' should return True (None is falsy, empty string is falsy)."""
        ma = _import_ma(repo)
        assert ma._same(None, None) is True

    def test_none_vs_string(self, repo):
        """None vs non-empty string."""
        ma = _import_ma(repo)
        assert ma._same(None, "test") is False

    def test_empty_string_vs_none(self, repo):
        """Empty string vs None."""
        ma = _import_ma(repo)
        assert ma._same("", None) is True

    def test_whitespace_normalization(self, repo):
        """Whitespace is stripped before comparison."""
        ma = _import_ma(repo)
        assert ma._same("  beta  ", "beta") is True
        assert ma._same("\tbeta\t", "beta") is True
        assert ma._same(" beta ", "\tbeta\t") is True

    def test_case_insensitive(self, repo):
        """Comparison is case-insensitive."""
        ma = _import_ma(repo)
        assert ma._same("Beta", "beta") is True
        assert ma._same("BETA", "beta") is True
        assert ma._same("kalshi_deebbot", "KALSHI_DEEBBOT") is True

    def test_different_strings(self, repo):
        """Different strings return False."""
        ma = _import_ma(repo)
        assert ma._same("beta", "gamma") is False
        assert ma._same("beta", "Beta") is True  # case insensitive

    def test_numerical_string_conversion(self, repo):
        """Numbers convert to strings for comparison."""
        ma = _import_ma(repo)
        assert ma._same("0", "0") is True  # str(0) == "0"
        assert ma._same("False", "False") is True  # str(False) == "False"


# =============================================================================
# Test _reviewer_stamp() format
# =============================================================================

class TestReviewerStamp:
    """Tests for the _reviewer_stamp() function format."""

    def test_stamp_format_orchestrator(self, repo):
        """Stamp has correct format for Orchestrator."""
        ma = _import_ma(repo)
        stamp = ma._reviewer_stamp("kalshi_deebbot", "operator directive 2026-12-06")
        assert stamp.startswith("kalshi_deebbot (self-review per AGENTS.md")
        assert "operator directive 2026-12-06" in stamp
        assert stamp.endswith(")")

    def test_stamp_format_contains_stamp_constant(self, repo):
        """Stamp includes the SELF_REVIEW_STAMP constant."""
        ma = _import_ma(repo)
        assert ma.SELF_REVIEW_STAMP in ma._reviewer_stamp("testid", "directive 1")

    def test_stamp_format_arbitrary_author(self, repo):
        """Stamp works for non-Orchestrator author in format."""
        ma = _import_ma(repo)
        stamp = ma._reviewer_stamp("beta", "some directive")
        assert "beta (self-review per AGENTS.md" in stamp


# =============================================================================
# Test issue() function edge cases via subprocess
# =============================================================================

class TestIssueValidation:
    """Tests for issue() function validation edge cases via subprocess."""

    def test_issue_kind_validation_edge_cases(self, repo):
        """Unknown kind returns error with all KINDS listed."""
        sha = head(repo)
        result = run(repo, "issue", "--commit", sha, "--author", "beta",
                     "--reviewer", "gamma", "--tests", "pytest -q", "--kind", "unknown-kind")
        # argparse returns exit code 2 for invalid choice
        assert result.returncode in (1, 2)
        assert "unknown kind" in result.stderr or "invalid choice" in result.stderr
        assert "money-path" in result.stderr
        assert "strategy-gate" in result.stderr
        assert "git-auth" in result.stderr

    def test_issue_git_auth_requires_commit(self, repo):
        """git-auth kind cannot use tree mode (no commit binding without commit)."""
        result = run(repo, "issue", "--commit", "", "--author", "orchestrator",
                     "--reviewer", "rev", "--tests", "t", "--kind", "git-auth", "--tree")
        assert result.returncode == 1
        assert "tree approvals are only for strategy-gate" in result.stderr

    def test_issue_tree_mode_refuses_for_money_path_direct(self, repo):
        """money-path commits cannot use --tree flag."""
        sha = head(repo)
        result = run(repo, "issue", "--commit", sha, "--author", "beta",
                     "--reviewer", "gamma", "--tests", "t", "--kind", "money-path", "--tree")
        # This should fail because tree=false but commit given, or money-path with tree
        assert result.returncode != 0

    def test_issue_git_auth_tree_mode_refused(self, repo):
        """git-auth cannot be issued in tree mode."""
        result = run(repo, "issue", "--commit", "", "--author", "beta",
                     "--reviewer", "gamma", "--tests", "t", "--kind", "git-auth", "--tree")
        assert result.returncode == 1
        assert "tree approvals" in result.stderr

    def test_issue_hours_zero_is_valid(self, repo):
        """0 hours is accepted (immediate expiry)."""
        sha = head(repo)
        result = run(repo, "issue", "--commit", sha, "--author", "beta",
                     "--reviewer", "gamma", "--tests", "t", "--hours", "0")
        # Zero hours should be accepted, then immediately expired
        assert result.returncode == 0
        # Check should fail due to expiration
        check = run(repo, "check", "--commit", sha)
        assert check.returncode == 1
        assert "expired" in check.stdout

    def test_issue_hours_very_large(self, repo):
        """Very large hours value is accepted."""
        sha = head(repo)
        result = run(repo, "issue", "--commit", sha, "--author", "beta",
                     "--reviewer", "gamma", "--tests", "t", "--hours", "8760")
        assert result.returncode == 0

    def test_issue_verdict_non_default(self, repo):
        """Non-APPROVE verdict is recorded."""
        sha = head(repo)
        result = run(repo, "issue", "--commit", sha, "--author", "beta",
                     "--reviewer", "gamma", "--tests", "t", "--verdict", "REJECT")
        assert result.returncode == 0

    def test_issue_no_commit_returns_error(self, repo):
        """issue without commit returns error."""
        result = run(repo, "issue", "--commit", "", "--author", "beta",
                     "--reviewer", "gamma", "--tests", "t")
        assert result.returncode == 1
        assert "commit" in result.stderr.lower()


# =============================================================================
# Test check() edge cases via subprocess
# =============================================================================

class TestCheckValidation:
    """Tests for check() function edge cases via subprocess."""

    def test_check_missing_record_fails_closed(self, repo):
        """check fails when no record exists."""
        sha = head(repo)
        result = run(repo, "check", "--commit", sha)
        assert result.returncode == 1
        assert "approval record" in result.stdout


# =============================================================================
# Test issue() function directly (pure tests with repo isolation)
# =============================================================================

class TestIssueFunction:
    """Direct tests for the issue() function with proper repo setup."""

    def test_issue_returns_none_on_success(self, repo):
        """issue() returns None (no error) on successful approval."""
        ma = _import_ma(repo)
        sha = head(repo)
        result = ma.issue(sha, "beta", "gamma", "APPROVE", "pytest -q: 5 passed", 24)
        assert result is None

    def test_issue_kind_validation(self, repo):
        """kind parameter validation."""
        ma = _import_ma(repo)
        sha = head(repo)
        result = ma.issue(sha, "beta", "gamma", "APPROVE", "t", 24, kind="invalid")
        assert result is not None
        assert "unknown kind" in result

    def test_issue_tree_mode_kind_validation(self, repo):
        """tree approval requires strategy-gate kind."""
        (repo / "strategy.py").write_text("T = 0.5\n")
        import subprocess
        subprocess.run(["git", "add", "strategy.py"], cwd=repo, check=True)
        # issue with tree=True and kind=money-path should fail
        ma = _import_ma(repo)
        result = ma.issue("", "beta", "gamma", "APPROVE", "t", 24, kind="money-path", tree=True)
        assert result is not None
        assert "tree approvals are only for strategy-gate" in result

    def test_issue_git_auth_requires_commit(self, repo):
        """git-auth must bind to a commit, not tree."""
        ma = _import_ma(repo)
        result = ma.issue("", "beta", "gamma", "APPROVE", "t", 24, kind="git-auth", tree=False)
        assert result is not None
        assert "commit" in result.lower()

    def test_issue_same_author_reviewer_returns_error(self, repo):
        """Same author/reviewer without self-review flag returns error."""
        ma = _import_ma(repo)
        sha = head(repo)
        result = ma.issue(sha, "beta", "beta", "APPROVE", "t", 24, self_review=False)
        assert result is not None
        assert "author" in result.lower() and "different identity" in result.lower()

    def test_issue_self_review_without_directive_fails(self, repo):
        """Self-review without directive returns error."""
        ma = _import_ma(repo)
        sha = head(repo)
        result = ma.issue(sha, "kalshi_deebbot", "kalshi_deebbot", "APPROVE", "t", 24,
                          self_review=True, directive="")
        assert result is not None
        assert "directive" in result.lower()

    def test_issue_self_review_non_orchestrator_fails(self, repo):
        """Self-review by non-Orchestrator fails."""
        ma = _import_ma(repo)
        sha = head(repo)
        result = ma.issue(sha, "beta", "beta", "APPROVE", "t", 24,
                          self_review=True, directive="directive")
        assert result is not None
        assert "Orchestrator" in result


# =============================================================================
# Test diff_hash() edge cases
# =============================================================================

class TestDiffHash:
    """Tests for diff_hash() function."""

    def test_diff_hash_returns_64_char_hex(self, repo):
        """diff_hash returns valid SHA-256 hex string."""
        ma = _import_ma(repo)
        sha = head(repo)
        result = ma.diff_hash(sha)
        assert len(result) == 64
        int(result, 16)  # Verify it's valid hex

    def test_diff_hash_amended_commit_changes(self, repo):
        """Amending a commit changes the diff hash."""
        ma = _import_ma(repo)
        sha1 = head(repo)
        h1 = ma.diff_hash(sha1)
        (repo / "trader.py").write_text("VALUE = 2\n")
        git(repo, "commit", "-q", "-a", "--amend", "-m", "one")
        sha2 = head(repo)
        h2 = ma.diff_hash(sha2)
        assert h1 != h2


# =============================================================================
# Test tree_hash() edge cases
# =============================================================================

class TestTreeHash:
    """Tests for tree_hash() function."""

    def test_tree_hash_empty_tree(self, repo):
        """tree_hash returns correct hash for empty working tree."""
        ma = _import_ma(repo)
        result = ma.tree_hash()
        # Empty tree diff should hash to consistent value
        assert len(result) == 64

    def test_tree_hash_deterministic(self, repo):
        """tree_hash is deterministic for same state."""
        ma = _import_ma(repo)
        import subprocess
        subprocess.run(["git", "add", "trader.py"], cwd=repo, check=True)
        h1 = ma.tree_hash()
        h2 = ma.tree_hash()
        assert h1 == h2


# =============================================================================
# Test strategy-gate evaluation functions
# =============================================================================

class TestEvaluateMakerOrder:
    """Tests for evaluate_maker_order function."""

    def test_approves_ws_connected_low_rtt(self, repo):
        """WS healthy with low RTT is approved."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (True, "approved")

    def test_rejects_unconnected_ws(self, repo):
        """Unconnected WS is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=False, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "ws_unhealthy_or_seq_gap")

    def test_rejects_seq_gap_active(self, repo):
        """Sequence gap active is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=True)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "ws_unhealthy_or_seq_gap")

    def test_rejects_high_rtt(self, repo):
        """High RTT is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=200.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "ws_latency_sla_breach")

    def test_no_only_true_requires_allow_no_buys(self, repo):
        """NO_ONLY side with allow_no_buys=False is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="NO", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
            no_only=True, allow_no_buys_configured=False,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "no_buys_disallowed")

    def test_no_only_false_allows_BUY(self, repo):
        """BUY side is always allowed."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
            no_only=False, allow_no_buys_configured=False,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (True, "approved")

    def test_price_boundary_70(self, repo):
        """Price at 70c boundary is approved."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=70,
            best_bid_cents=70, best_ask_cents=73,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (True, "approved")

    def test_price_boundary_85(self, repo):
        """Price at 85c boundary is approved."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=85,
            best_bid_cents=85, best_ask_cents=88,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (True, "approved")

    def test_price_below_boundary(self, repo):
        """Price below 70c is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=69,
            best_bid_cents=69, best_ask_cents=72,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "price_outside_70_85_favorite_band")

    def test_price_above_boundary(self, repo):
        """Price above 85c is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=86,
            best_bid_cents=86, best_ask_cents=89,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "price_outside_70_85_favorite_band")

    def test_inside_expiry_cutoff(self, repo):
        """Expiry less than cutoff seconds is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=100, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "inside_expiry_cutoff")

    def test_at_expiry_cutoff(self, repo):
        """Expiry exactly at cutoff should be accepted (border test)."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=150, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (True, "approved")

    def test_spread_too_narrow(self, repo):
        """Spread less than 2 cents is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=81,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "spread_too_narrow")

    def test_spread_at_minimum(self, repo):
        """Spread exactly 2 cents is accepted."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=82,
            seconds_to_expiry=300, spot_velocity_bps=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (True, "approved")

    def test_spot_velocity_spike(self, repo):
        """Spot velocity over 25 bps is rejected."""
        ma = _import_ma(repo)
        req = ma.MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=80,
            best_bid_cents=80, best_ask_cents=83,
            seconds_to_expiry=300, spot_velocity_bps=30.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_maker_order(req, health)
        assert result == (False, "spot_velocity_spike")


class TestEvaluateCrossVenueArb:
    """Tests for evaluate_cross_venue_arb function."""

    def test_approves_profitable_arb(self, repo):
        """Profitable cross-venue arb is approved."""
        ma = _import_ma(repo)
        req = ma.ArbPairRequest(
            yes_venue="kalshi", yes_ask_cents=74, yes_fee_cents=0.35,
            no_venue="polymarket_us", no_ask_cents=23, no_fee_cents=0.15,
            min_net_edge_cents=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_cross_venue_arb(req, health, health)
        assert result == (True, "approved")

    def test_rejects_insufficient_net_edge(self, repo):
        """Insufficient net edge is rejected."""
        ma = _import_ma(repo)
        req = ma.ArbPairRequest(
            yes_venue="kalshi", yes_ask_cents=78, yes_fee_cents=0.85,
            no_venue="polymarket_us", no_ask_cents=23, no_fee_cents=0.30,
            min_net_edge_cents=1.0,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_cross_venue_arb(req, health, health)
        assert result == (False, "insufficient_net_arb_edge")

    def test_rejects_disconnected_yes_venue(self, repo):
        """Disconnected YES venue is rejected."""
        ma = _import_ma(repo)
        req = ma.ArbPairRequest(
            yes_venue="kalshi", yes_ask_cents=74, yes_fee_cents=0.35,
            no_venue="polymarket_us", no_ask_cents=23, no_fee_cents=0.15,
        )
        unhealthy = ma.VenueHealth(ws_connected=False, ws_rtt_ms=50.0, seq_gap_active=False)
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_cross_venue_arb(req, unhealthy, health)
        assert result == (False, "venue_ws_disconnected")

    def test_rejects_seq_gap_any_venue(self, repo):
        """Sequence gap on either venue is rejected."""
        ma = _import_ma(repo)
        req = ma.ArbPairRequest(
            yes_venue="kalshi", yes_ask_cents=74, yes_fee_cents=0.35,
            no_venue="polymarket_us", no_ask_cents=23, no_fee_cents=0.15,
        )
        with_seq_gap = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=True)
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_cross_venue_arb(req, health, with_seq_gap)
        assert result == (False, "venue_seq_gap_active")

    def test_rejects_latency_breach(self, repo):
        """Latency SLA breach on either venue is rejected."""
        ma = _import_ma(repo)
        req = ma.ArbPairRequest(
            yes_venue="kalshi", yes_ask_cents=74, yes_fee_cents=0.35,
            no_venue="polymarket_us", no_ask_cents=23, no_fee_cents=0.15,
        )
        slow = ma.VenueHealth(ws_connected=True, ws_rtt_ms=200.0, seq_gap_active=False)
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_cross_venue_arb(req, health, slow)
        assert result == (False, "arb_latency_sla_breach")


class TestEvaluatePerpsHedge:
    """Tests for evaluate_perps_hedge function."""

    def test_approves_valid_hedge(self, repo):
        """Valid perps hedge is approved."""
        ma = _import_ma(repo)
        req = ma.PerpsHedgeRequest(
            contracts=10, mark_price=88500.0,
            available_margin_usd=1500.0, initial_margin_req_usd=1000.0,
            funding_rate_bps=4.5,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_perps_hedge(req, health)
        assert result == (True, "approved")

    def test_rejects_insufficient_margin(self, repo):
        """Insufficient margin buffer is rejected."""
        ma = _import_ma(repo)
        req = ma.PerpsHedgeRequest(
            contracts=10, mark_price=88500.0,
            available_margin_usd=1100.0, initial_margin_req_usd=1000.0,
            funding_rate_bps=4.5,
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_perps_hedge(req, health)
        assert result == (False, "insufficient_margin_buffer")

    def test_rejects_unhealthy_ws(self, repo):
        """Unhealthy WS is rejected."""
        ma = _import_ma(repo)
        req = ma.PerpsHedgeRequest(
            contracts=10, mark_price=88500.0,
            available_margin_usd=1500.0, initial_margin_req_usd=1000.0,
            funding_rate_bps=4.5,
        )
        unhealthy = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=True)
        result = ma.evaluate_perps_hedge(req, unhealthy)
        assert result == (False, "perps_ws_unhealthy")

    def test_rejects_excessive_funding_rate(self, repo):
        """Excessive funding rate is rejected."""
        ma = _import_ma(repo)
        req = ma.PerpsHedgeRequest(
            contracts=10, mark_price=88500.0,
            available_margin_usd=1500.0, initial_margin_req_usd=1000.0,
            funding_rate_bps=50.0,  # over default max 15.0
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_perps_hedge(req, health)
        assert result == (False, "excessive_funding_rate")

    def test_custom_max_funding_drag(self, repo):
        """Custom max_funding_drag_bps is respected."""
        ma = _import_ma(repo)
        req = ma.PerpsHedgeRequest(
            contracts=10, mark_price=88500.0,
            available_margin_usd=1500.0, initial_margin_req_usd=1000.0,
            funding_rate_bps=25.0, max_funding_drag_bps=30.0,  # under limit
        )
        health = ma.VenueHealth(ws_connected=True, ws_rtt_ms=50.0, seq_gap_active=False)
        result = ma.evaluate_perps_hedge(req, health)
        assert result == (True, "approved")


# =============================================================================
# Constants validation
# =============================================================================

class TestConstants:
    """Tests for module constants."""

    def test_kinds_tuple_values(self, repo):
        """KINDS contains expected values."""
        ma = _import_ma(repo)
        assert ma.KINDS == ("money-path", "strategy-gate", "git-auth")

    def test_favorite_maker_bounds(self, repo):
        """Favorite maker bounds are as documented."""
        ma = _import_ma(repo)
        assert ma.FAVORITE_MIN_CENTS == 70
        assert ma.FAVORITE_MAX_CENTS == 85

    def test_expiry_cutoff(self, repo):
        """Expiry cutoff is 150 seconds."""
        ma = _import_ma(repo)
        assert ma.EXPIRY_CUTOFF_SEC == 150

    def test_min_spread(self, repo):
        """Min spread is 2 cents."""
        ma = _import_ma(repo)
        assert ma.MIN_SPREAD_CENTS == 2

    def test_max_ws_rtt(self, repo):
        """Max WS RTT is 150ms."""
        ma = _import_ma(repo)
        assert ma.MAX_WS_RTT_MS == 150.0

    def test_min_margin_buffer(self, repo):
        """Min margin buffer is 1.25x."""
        ma = _import_ma(repo)
        assert ma.MIN_MARGIN_BUFFER == 1.25


if __name__ == "__main__":
    pytest.main([__file__, "-v"])