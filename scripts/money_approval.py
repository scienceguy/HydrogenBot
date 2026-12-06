#!/usr/bin/env python3
"""Fail closed unless a money-path commit carries a review verdict and an
explicit approval bound to that exact diff.

    python scripts/money_approval.py issue --commit <sha> --author <id> \
        --reviewer <id> --verdict APPROVE --tests "<command + result>" --hours 24
    python scripts/money_approval.py check --commit <sha>

`check` exits 0 only when, for that commit: the diff hash still matches, the
recorded base is the commit's parent, the verdict is APPROVE, test evidence is
recorded, and the approval has not expired. Any mismatch is a hard failure: a
stale or edited approval is worthless by construction. Records live in
.opencode/approvals/ (gitignored), so nothing here is committed and no secret
can be.

REVIEWER IDENTITY (the 2026-12-06 amendment): the default rule is unchanged and
is a hard one - the reviewer must be a DIFFERENT identity from the author, so no
subagent may ever approve its own work. The ORCHESTRATOR may additionally issue
a SELF-REVIEW approval, an operator directive (2026-12-06) that exists because a
money-path fix otherwise serialises behind a free reviewer slot while the three
rolling lanes are busy on disjoint scopes. That path is narrow and auditable:

  * it requires an explicit --self-review flag AND --directive "<the operator
    directive and its date>", so a self-review can never be recorded by accident
    or by omission;
  * it is allowed ONLY for the ORCHESTRATOR identity (MONEY_APPROVAL_ORCHESTRATOR,
    default kalshi_deebbot) - every other identity still gets the refusal;
  * the record stamps the reviewer as "<id> (self-review per AGENTS.md 5a/5-alt,
    operator directive <directive>)" so the audit trail names who granted it and
    on what authority, and `check` re-verifies that stamp;
  * a change that relaxes a risk cap, moves a sizing bound, or alters the LLM
    consensus gating STILL needs a different-identity review (AGENTS.md 5a(e)) -
    this tool cannot tell those apart, so the discipline is the human one and the
    record is what makes an abuse of it visible.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(os.environ.get("MONEY_APPROVAL_ROOT") or Path(__file__).resolve().parents[1])
STORE = ROOT / ".opencode" / "approvals"
ORCHESTRATOR = os.environ.get("MONEY_APPROVAL_ORCHESTRATOR") or "kalshi_deebbot"
SELF_REVIEW_STAMP = "self-review per AGENTS.md 5a/5-alt, operator directive"


def git(*args):
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


def diff_hash(commit):
    """Hash of the commit's exact content diff (message excluded)."""
    diff = subprocess.run(
        ["git", "show", "--format=", "--binary", commit],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    return hashlib.sha256(diff).hexdigest()


def record_path(commit, kind="money-path", tree=False):
    name = "tree" if tree else commit
    return STORE / f"{kind}.{name}.json"


def tree_hash():
    """Hash of the current uncommitted working-tree diff (staged + unstaged).

    Lets the Orchestrator approve a strategy-gate change BEFORE it is
    committed: the approval binds to the exact diff content, so any later
    edit to the working tree invalidates it, same fail-closed property as
    commit approvals.
    """
    diff = subprocess.run(
        ["git", "diff", "HEAD", "--binary"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    return hashlib.sha256(diff).hexdigest()


KINDS = ("money-path", "strategy-gate", "git-auth")


def _same(a, b):
    return str(a or "").strip().lower() == str(b or "").strip().lower()


def _reviewer_stamp(author, directive):
    return "%s (%s %s)" % (author, SELF_REVIEW_STAMP, directive.strip())


def issue(commit, author, reviewer, verdict, tests, hours, kind="money-path",
          tree=False, self_review=False, directive=None):
    """Record one approval. Returns an error string, or None on success."""
    if kind not in KINDS:
        return "unknown kind %r (expected one of %s)" % (kind, ", ".join(KINDS))
    if tree and kind != "strategy-gate":
        return "tree approvals are only for strategy-gate changes; money-path commits need a commit"
    if kind == "git-auth" and not commit:
        return "git-auth binds to a specific commit"
    if not tree and not commit:
        return "refusing to record an approval with no commit"

    if _same(reviewer, author):
        # The hard rule, kept for every identity except the explicitly
        # operator-authorised Orchestrator self-review path.
        if not self_review:
            return ("refusing to record an approval by the author (%s): the reviewer must be a "
                    "different identity unless the Orchestrator passes --self-review with "
                    "--directive (operator directive 2026-12-06)" % author)
        if not (directive and directive.strip()):
            return ("self-review requires --directive '<the operator directive and its date>' - "
                    "the record must name what authorised it")
        if not _same(author, ORCHESTRATOR):
            return ("self-review is only for the Orchestrator identity (%s), not %s"
                    % (ORCHESTRATOR, author))
        reviewer = _reviewer_stamp(author, directive)
    elif self_review:
        return "--self-review is only valid when author and reviewer are the same identity"

    if tree:
        base = None
    else:
        try:
            base = git("rev-parse", f"{commit}^")
        except subprocess.CalledProcessError:
            base = None
    record = {
        "kind": kind,
        "tree": tree,
        "commit": None if tree else commit,
        "base": base,
        "tree_sha256": tree_hash() if tree else None,
        "diff_sha256": None if tree else diff_hash(commit),
        "author": author,
        "reviewer": reviewer,
        "self_review": bool(self_review),
        "directive": (directive.strip() if directive else None),
        "verdict": verdict,
        "tests": tests,
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(),
    }
    STORE.mkdir(parents=True, exist_ok=True)
    record_path(commit, kind, tree).write_text(json.dumps(record, indent=2) + "\n")
    return None


def check(commit, kind="money-path", tree=False):
    """List of failure reasons; empty means the approval is valid."""
    path = record_path(commit, kind, tree)
    if not path.exists():
        return ["no %s approval record for %s (issue one first)"
                % (kind, "the current tree" if tree else commit)]
    try:
        rec = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return ["approval record unreadable: %s" % exc]

    reasons = []
    if rec.get("verdict") != "APPROVE":
        reasons.append("verdict is %r, not APPROVE" % rec.get("verdict"))
    author = rec.get("author")
    reviewer = str(rec.get("reviewer", ""))
    if rec.get("self_review"):
        # a self-review record is valid only if it carries the stamp it must
        # carry and the directive that authorised it - otherwise someone
        # edited the record after the fact.
        if not rec.get("directive"):
            reasons.append("self-review record carries no directive reference")
        if not reviewer.startswith("%s (%s" % (author, SELF_REVIEW_STAMP)):
            reasons.append("self-review reviewer stamp is malformed: %r" % reviewer)
        if not _same(author, ORCHESTRATOR):
            reasons.append("self-review recorded for a non-Orchestrator identity (%s)" % author)
    elif _same(reviewer, author):
        reasons.append("reviewer and author are the same identity (%s)" % reviewer)
    if not str(rec.get("tests", "")).strip():
        reasons.append("no test evidence recorded")
    if tree:
        if rec.get("tree_sha256") != tree_hash():
            reasons.append("working-tree diff no longer matches the approved hash")
    else:
        if rec.get("diff_sha256") != diff_hash(commit):
            reasons.append("diff content no longer matches the approved hash")
    try:
        if datetime.fromisoformat(rec["expires_at"]) <= datetime.now(timezone.utc):
            reasons.append("approval expired at %s" % rec["expires_at"])
    except (KeyError, ValueError):
        reasons.append("approval has no valid expires_at")
    if not tree:
        try:
            if git("rev-parse", f"{commit}^") != rec.get("base"):
                reasons.append("base commit differs from the approved base")
        except subprocess.CalledProcessError:
            if rec.get("base") is not None:
                reasons.append("commit has no parent to match the approved base")
    return reasons


# --- Strategy-gate evaluation (pure functions, no I/O) -------------------
# Enforces the operator directive (2026-12-03): favorite-maker 70-85c band on
# YES and NO, late-window cutoff, spread/velocity guards, WS health circuit
# breakers, cross-venue arb net-edge gate, and Kalshi perps margin/funding
# guards. These functions are what tests/test_money_approval.py wires against.

FAVORITE_MIN_CENTS = 70
FAVORITE_MAX_CENTS = 85
EXPIRY_CUTOFF_SEC = 150
MIN_SPREAD_CENTS = 2
MAX_WS_RTT_MS = 150.0
MIN_MARGIN_BUFFER = 1.25


def _default_allow_no_buys(no_only, dry_run=False, configured=None):
    """Gate-level mirror of config._default_allow_no_buys: both sides permitted
    unless NO_ONLY, explicit configured value wins."""
    if configured is not None:
        return bool(configured)
    return not no_only


@dataclass
class VenueHealth:
    ws_connected: bool
    ws_rtt_ms: float
    seq_gap_active: bool


@dataclass
class MakerOrderRequest:
    venue: str
    side: str
    price_cents: int
    best_bid_cents: int
    best_ask_cents: int
    seconds_to_expiry: int
    spot_velocity_bps: float
    no_only: bool = False
    allow_no_buys_configured: Optional[bool] = None


@dataclass
class ArbPairRequest:
    yes_venue: str
    yes_ask_cents: int
    yes_fee_cents: float
    no_venue: str
    no_ask_cents: int
    no_fee_cents: float
    min_net_edge_cents: float = 1.0


@dataclass
class PerpsHedgeRequest:
    contracts: int
    mark_price: float
    available_margin_usd: float
    initial_margin_req_usd: float
    funding_rate_bps: float
    max_funding_drag_bps: float = 15.0


def evaluate_maker_order(req: MakerOrderRequest, health: VenueHealth) -> tuple:
    if not health.ws_connected or health.seq_gap_active:
        return False, "ws_unhealthy_or_seq_gap"
    if health.ws_rtt_ms > MAX_WS_RTT_MS:
        return False, "ws_latency_sla_breach"
    if req.side == "NO" and not _default_allow_no_buys(
        req.no_only, configured=req.allow_no_buys_configured
    ):
        return False, "no_buys_disallowed"
    if not (FAVORITE_MIN_CENTS <= req.price_cents <= FAVORITE_MAX_CENTS):
        return False, "price_outside_70_85_favorite_band"
    if req.seconds_to_expiry < EXPIRY_CUTOFF_SEC:
        return False, "inside_expiry_cutoff"
    if (req.best_ask_cents - req.best_bid_cents) < MIN_SPREAD_CENTS:
        return False, "spread_too_narrow"
    if abs(req.spot_velocity_bps) > 25.0:
        return False, "spot_velocity_spike"
    return True, "approved"


def evaluate_cross_venue_arb(
    req: ArbPairRequest, yes_health: VenueHealth, no_health: VenueHealth
) -> tuple:
    if not (yes_health.ws_connected and no_health.ws_connected):
        return False, "venue_ws_disconnected"
    if yes_health.seq_gap_active or no_health.seq_gap_active:
        return False, "venue_seq_gap_active"
    if max(yes_health.ws_rtt_ms, no_health.ws_rtt_ms) > MAX_WS_RTT_MS:
        return False, "arb_latency_sla_breach"

    total_cost = req.yes_ask_cents + req.no_ask_cents + req.yes_fee_cents + req.no_fee_cents
    net_edge = 100.0 - total_cost
    if net_edge < req.min_net_edge_cents:
        return False, "insufficient_net_arb_edge"
    return True, "approved"


def evaluate_perps_hedge(req: PerpsHedgeRequest, health: VenueHealth) -> tuple:
    if not health.ws_connected or health.seq_gap_active:
        return False, "perps_ws_unhealthy"
    if req.available_margin_usd < req.initial_margin_req_usd * MIN_MARGIN_BUFFER:
        return False, "insufficient_margin_buffer"
    if abs(req.funding_rate_bps) > req.max_funding_drag_bps:
        return False, "excessive_funding_rate"
    return True, "approved"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Exact-diff money-path approval gate")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("issue", help="record an approval for one commit or the working tree")
    p.add_argument("--commit", default="")
    p.add_argument("--author", required=True)
    p.add_argument("--reviewer", required=True)
    p.add_argument("--verdict", default="APPROVE")
    p.add_argument("--tests", required=True, help="command(s) run and the result")
    p.add_argument("--hours", type=int, default=24)
    p.add_argument("--kind", default="money-path", choices=list(KINDS),
                   help="money-path commit, or strategy-gate change")
    p.add_argument("--tree", action="store_true",
                   help="approve the uncommitted working-tree diff (strategy-gate only)")
    p.add_argument("--self-review", action="store_true",
                   help="Orchestrator self-review (operator directive 2026-12-06): requires "
                        "--directive and the Orchestrator identity; every other identity is refused")
    p.add_argument("--directive", default="",
                   help="the operator directive that authorised a self-review, quoted verbatim")

    c = sub.add_parser("check", help="verify the approval for one commit or the working tree")
    c.add_argument("--commit", default="")
    c.add_argument("--kind", default="money-path", choices=list(KINDS))
    c.add_argument("--tree", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "issue":
        err = issue(args.commit, args.author, args.reviewer, args.verdict, args.tests,
                    args.hours, kind=args.kind, tree=args.tree,
                    self_review=args.self_review, directive=args.directive)
        if err:
            print("error: %s" % err, file=sys.stderr)
            return 1
        print("recorded approval %s" % record_path(args.commit, args.kind, args.tree))
        return 0

    reasons = check(args.commit, kind=args.kind, tree=args.tree)
    if reasons:
        for r in reasons:
            print("error: %s" % r)
        return 1
    print("approval valid for %s" % ("the current tree" if args.tree else args.commit))
    return 0


if __name__ == "__main__":
    sys.exit(main())