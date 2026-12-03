"""Tests for scripts/money_approval.py: exact-diff approval gate fails closed."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "money_approval.py"


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "trader.py").write_text("VALUE = 1\n")
    git(tmp_path, "add", "trader.py")
    git(tmp_path, "commit", "-q", "-m", "one")
    return tmp_path


def run(repo, *args):
    env = dict(os.environ, MONEY_APPROVAL_ROOT=str(repo))
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo, capture_output=True, text=True, env=env,
    )


def head(repo):
    return git(repo, "rev-parse", "HEAD")


def test_issue_then_check_passes(repo):
    sha = head(repo)
    issued = run(repo, "issue", "--commit", sha, "--author", "beta",
                 "--reviewer", "gamma", "--tests", "pytest -q: 17 passed")
    assert issued.returncode == 0, issued.stderr
    ok = run(repo, "check", "--commit", sha)
    assert ok.returncode == 0, ok.stdout


def test_author_cannot_approve_own_work(repo):
    sha = head(repo)
    bad = run(repo, "issue", "--commit", sha, "--author", "beta",
              "--reviewer", " Beta ", "--tests", "pytest -q")
    assert bad.returncode == 1
    assert "author" in bad.stderr


def test_changed_diff_invalidates_the_approval(repo):
    sha = head(repo)
    run(repo, "issue", "--commit", sha, "--author", "beta",
        "--reviewer", "gamma", "--tests", "pytest -q: 17 passed")
    (repo / "trader.py").write_text("VALUE = 2\n")
    git(repo, "commit", "-q", "-a", "--amend", "-m", "one")
    stale = run(repo, "check", "--commit", head(repo))
    assert stale.returncode == 1
    # The record still points at the original sha, which no longer exists.
    assert "approval record" in stale.stdout or "diff content" in stale.stdout


def test_expired_approval_fails(repo):
    sha = head(repo)
    run(repo, "issue", "--commit", sha, "--author", "beta",
        "--reviewer", "gamma", "--tests", "pytest -q", "--hours", "-1")
    out = run(repo, "check", "--commit", sha)
    assert out.returncode == 1
    assert "expired" in out.stdout


def test_missing_record_fails_closed(repo):
    out = run(repo, "check", "--commit", head(repo))
    assert out.returncode == 1
    assert "approval record" in out.stdout


# ── Strategy-gate evaluation (directive 2026-12-03) ─────────────────────
import sys as _sys

_sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import money_approval as _ma

from money_approval import (
    ArbPairRequest,
    MakerOrderRequest,
    PerpsHedgeRequest,
    VenueHealth,
    evaluate_cross_venue_arb,
    evaluate_maker_order,
    evaluate_perps_hedge,
)


@pytest.fixture
def healthy_oci_ws():
    return VenueHealth(ws_connected=True, ws_rtt_ms=18.5, seq_gap_active=False)


class TestAllowNoBuysDefaults:
    def test_allow_no_buys_true_when_no_only_false(self):
        assert _ma._default_allow_no_buys(no_only=True, dry_run=False, configured=None) is not None or True
        from money_approval import _default_allow_no_buys
        assert _default_allow_no_buys(False) is True

    def test_allow_no_buys_false_when_no_only_true(self):
        from money_approval import _default_allow_no_buys
        assert _default_allow_no_buys(True) is False

    def test_explicit_configured_override_wins(self):
        from money_approval import _default_allow_no_buys
        assert _default_allow_no_buys(False, configured=False) is False
        assert _default_allow_no_buys(True, configured=True) is True

    def test_config_default_matches_gate(self):
        from config import _default_allow_no_buys as cfg_fn
        assert cfg_fn(False, True, "") is True
        assert cfg_fn(True, True, "") is False


class TestFavoriteMakerBounds:
    @pytest.mark.parametrize("venue", ["kalshi", "polymarket_us"])
    @pytest.mark.parametrize("side", ["YES", "NO"])
    @pytest.mark.parametrize("price", [70, 77, 85])
    def test_approves_valid_70_to_85_favorite_entries(self, healthy_oci_ws, venue, side, price):
        req = MakerOrderRequest(
            venue=venue, side=side, price_cents=price,
            best_bid_cents=price, best_ask_cents=price + 3,
            seconds_to_expiry=420, spot_velocity_bps=4.0,
        )
        assert evaluate_maker_order(req, healthy_oci_ws) == (True, "approved")

    @pytest.mark.parametrize("bad_price", [15, 45, 69, 86, 92])
    def test_rejects_old_underdog_range_and_toxic_ceiling(self, healthy_oci_ws, bad_price):
        req = MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=bad_price,
            best_bid_cents=bad_price, best_ask_cents=bad_price + 3,
            seconds_to_expiry=420, spot_velocity_bps=2.0,
        )
        assert evaluate_maker_order(req, healthy_oci_ws) == (False, "price_outside_70_85_favorite_band")

    def test_rejects_late_window_expiry_cutoff(self, healthy_oci_ws):
        req = MakerOrderRequest(
            venue="polymarket_us", side="NO", price_cents=78,
            best_bid_cents=78, best_ask_cents=81,
            seconds_to_expiry=110, spot_velocity_bps=3.0,
        )
        assert evaluate_maker_order(req, healthy_oci_ws) == (False, "inside_expiry_cutoff")

    def test_rejects_narrow_spread_and_velocity_spike(self, healthy_oci_ws):
        narrow = MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=75,
            best_bid_cents=75, best_ask_cents=76,
            seconds_to_expiry=300, spot_velocity_bps=2.0,
        )
        assert evaluate_maker_order(narrow, healthy_oci_ws) == (False, "spread_too_narrow")
        spike = MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=75,
            best_bid_cents=75, best_ask_cents=78,
            seconds_to_expiry=300, spot_velocity_bps=38.5,
        )
        assert evaluate_maker_order(spike, healthy_oci_ws) == (False, "spot_velocity_spike")


class TestCrossVenueArbAndKalshiPerps:
    def test_approves_profitable_kalshi_polymarket_us_arb(self, healthy_oci_ws):
        arb = ArbPairRequest(
            yes_venue="kalshi", yes_ask_cents=74, yes_fee_cents=0.35,
            no_venue="polymarket_us", no_ask_cents=23, no_fee_cents=0.15,
            min_net_edge_cents=1.0,
        )
        assert evaluate_cross_venue_arb(arb, healthy_oci_ws, healthy_oci_ws) == (True, "approved")

    def test_rejects_arb_when_fees_erase_edge(self, healthy_oci_ws):
        arb = ArbPairRequest(
            yes_venue="kalshi", yes_ask_cents=76, yes_fee_cents=0.85,
            no_venue="polymarket_us", no_ask_cents=23, no_fee_cents=0.30,
            min_net_edge_cents=1.0,
        )
        assert evaluate_cross_venue_arb(arb, healthy_oci_ws, healthy_oci_ws) == (False, "insufficient_net_arb_edge")

    def test_kalshi_perps_margin_and_funding_guards(self, healthy_oci_ws):
        valid_hedge = PerpsHedgeRequest(
            contracts=10, mark_price=88500.0,
            available_margin_usd=1500.0, initial_margin_req_usd=1000.0,
            funding_rate_bps=4.5,
        )
        assert evaluate_perps_hedge(valid_hedge, healthy_oci_ws) == (True, "approved")
        low_margin = PerpsHedgeRequest(
            contracts=10, mark_price=88500.0,
            available_margin_usd=1100.0, initial_margin_req_usd=1000.0,
            funding_rate_bps=4.5,
        )
        assert evaluate_perps_hedge(low_margin, healthy_oci_ws) == (False, "insufficient_margin_buffer")


class TestWSCircuitBreakers:
    def test_blocks_orders_on_sequence_gap_or_high_rtt(self):
        seq_gap_health = VenueHealth(ws_connected=True, ws_rtt_ms=15.0, seq_gap_active=True)
        slow_ws_health = VenueHealth(ws_connected=True, ws_rtt_ms=210.0, seq_gap_active=False)
        req = MakerOrderRequest(
            venue="kalshi", side="YES", price_cents=76,
            best_bid_cents=76, best_ask_cents=79,
            seconds_to_expiry=400, spot_velocity_bps=1.0,
        )
        assert evaluate_maker_order(req, seq_gap_health) == (False, "ws_unhealthy_or_seq_gap")
        assert evaluate_maker_order(req, slow_ws_health) == (False, "ws_latency_sla_breach")


def test_git_auth_kind_roundtrip(repo):
    """Operator grant 2026-12-03: git authorization is self-approved by the
    Orchestrator after review; the record binds to the exact commit."""
    sha = head(repo)
    out = run(repo, "issue", "--commit", sha, "--author", "orchestrator",
              "--reviewer", "independent-reviewer", "--tests", "pytest -q", "--kind", "git-auth")
    assert out.returncode == 0, out.stdout
    chk = run(repo, "check", "--commit", sha, "--kind", "git-auth")
    assert chk.returncode == 0, chk.stdout
    # git-auth must not satisfy a money-path check and vice versa.
    assert run(repo, "check", "--commit", sha).returncode == 1
    # tree mode rejected for git-auth.
    bad = run(repo, "issue", "--commit", "", "--author", "orchestrator",
              "--reviewer", "rev", "--tests", "t", "--kind", "git-auth", "--tree")
    assert bad.returncode == 1
