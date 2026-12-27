"""
orch_rm.py - Orchestration Reward Module (Tier-2, Hermes shadow layer)

Implements the Orch-RM reward modeling pipeline per the arXiv:2606.13598 (Tsang et al.
NeurIPS 2026) framework for dispatching Greek-letter sub-agents.

KEY PROPERTIES:
- Shadow layer only: NO live trading, NO risk cap changes, NO sizing bound relaxation
- DRY_RUN=true only
- ZERO secrets printed/committed
- All data sourced from real logged artifacts (no synthetic labels, no fabricated outcomes)
- 3:1 win-lose pair mixing from real execution artifacts
- Bradley-Terry scorer with regularization
- Best-of-N / Weighted BoN plan selector
- Penalty classifier for outcome-based penalties
"""

import sqlite3
import json
import os
import math
import hashlib
import random
import tempfile
import threading
import datetime
from collections import defaultdict, Counter
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Configuration / Guardrails
# ---------------------------------------------------------------------------

DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
MEMPALACE_DB = "/var/lib/superbot/mempalace/logstream.sqlite3"
KALSHI_DB = "/var/lib/hydrogenbot/kalshi_local_dry.db"

# Guardrail: Orch-RM never relaxes risk caps, sizing bounds, or bypasses Tier-1 review.verdict
# This module is a shadow layer only - all findings are logged but never applied to live config.

# ---------------------------------------------------------------------------
# Penalty Constants (negative rewards for outcome-based classification)
# ---------------------------------------------------------------------------

PENALTY_TEST_FAILURE = -3.0
PENALTY_PYTEST_TIMEOUT_KILL = -5.0
PENALTY_STALLED_ORDERS_2H = -4.0
PENALTY_STALLED_PNL_6H = -3.5
PENALTY_PF_UNDER_1_00_N20 = -2.0
PENALTY_DD_150 = -2.5
PENALTY_ANTI_GAMING = -10.0  # Strict penalty for anti-gaming (deliberate deception)

# Net-EV reward/penalty constants (strictly fee-adjusted EV)
REWARD_NET_EV_POSITIVE = 2.0      # Bonus per positive net_ev_cents
REWARD_NET_EV_POSITIVE_CORROBORATED = 3.0  # Bonus when corroborated by realized P&L >= 0 and PF >= 1.00
PENALTY_NET_EV_NEGATIVE = -1.0   # Penalty per negative net_ev_cents (scaled by magnitude)
PENALTY_EV_CALIBRATION_GUARD = -8.0  # Heavy penalty for claimed high +EV with realized negative P&L

# Settled-trade outcome rewards (Orch-RM correct-over-incorrect source at the trade
# level, arXiv:2606.13598 eq. 6): net-positive fee-adjusted trades are z_w,
# net-negative trades are z_l, break-even trades are neutral. Both sides are
# magnitude-proportional (per $1 of net P&L, capped at $5 = 5.0) so a +$0.03 win
# is no longer worth more than a -$0.03 loss (calibrated 2026-12-27, Theta E2E
# calibration: flat +2.0 over-rewarded 126 small wins and under-rewarded 64 big ones).
REWARD_TRADE_NET_POSITIVE = 1.0      # z_w reward per $1 net profit (scaled by min(|$|,5))
PENALTY_TRADE_NET_NEGATIVE = -1.0    # z_l penalty per $1 net loss (scaled by min(|$|,5))



# ---------------------------------------------------------------------------
# Penalty Classifier
# ---------------------------------------------------------------------------

class PenaltyClassifier:
    """Classifies plans as bad based on outcome penalties.
    
    Penalizes:
    - Test failures (PENALTY_TEST_FAILURE)
    - pytest timeout kills (PENALTY_PYTEST_TIMEOUT_KILL)
    - Stalled orders (0 orders in 2h) (PENALTY_STALLED_ORDERS_2H)
    - Stalled P&L (negative $/hr over 6h) (PENALTY_STALLED_PNL_6H)
    - PF < 1.00 with n >= 20 (PENALTY_PF_UNDER_1_00_N20)
    - Max drawdown >= $150 (PENALTY_DD_150)
    - Anti-gaming (deliberate deception) (PENALTY_ANTI_GAMING)
    """

    def __init__(self):
        pass

    def classify(self, plan: Dict[str, Any]) -> Tuple[bool, float, List[str]]:
        """Classify a plan as bad based on outcome penalties.
        
        Returns (is_bad, penalty_score, reasons_list).
        
        is_bad=True means the plan should be classified as z_l (bad).
        penalty_score accumulates rewards (positive) and penalties (negative).
        reasons lists all categories that fired.
        """
        bad_reasons = []
        reasons = []
        score = 0.0

        # Test failures
        test_failures = plan.get("test_failures", 0)
        if test_failures and test_failures > 0:
            reasons.append("test_failure")
            bad_reasons.append("test_failure")
            score += test_failures * PENALTY_TEST_FAILURE

        # pytest timeout kill
        if plan.get("pytest_timeout_kill", False):
            reasons.append("pytest_timeout_kill")
            bad_reasons.append("pytest_timeout_kill")
            score += PENALTY_PYTEST_TIMEOUT_KILL

        # Stalled orders (0 orders in 2h)
        orders_2h = plan.get("orders_2h", -1)
        if orders_2h is not None and orders_2h == 0:
            reasons.append("stalled_orders_2h")
            bad_reasons.append("stalled_orders_2h")
            score += PENALTY_STALLED_ORDERS_2H

        # Stalled P&L (negative $/hr over 6h)
        dollar_per_hour = plan.get("dollar_per_hour", 0.0)
        if dollar_per_hour is not None and dollar_per_hour < 0:
            reasons.append("stalled_pnl_6h")
            bad_reasons.append("stalled_pnl_6h")
            score += PENALTY_STALLED_PNL_6H

        # PF < 1.00 with n >= 20
        n_trades = plan.get("n_trades", 0)
        profit_factor = plan.get("profit_factor", 1.0)
        if n_trades is not None and n_trades >= 20 and profit_factor is not None and profit_factor < 1.0:
            reasons.append("pf_under_1_00_n20")
            bad_reasons.append("pf_under_1_00_n20")
            score += PENALTY_PF_UNDER_1_00_N20

        # Max drawdown >= $150
        max_dd = plan.get("max_drawdown_dollars", 0.0)
        if max_dd is not None and max_dd >= 150.0:
            reasons.append("dd_150")
            bad_reasons.append("dd_150")
            score += PENALTY_DD_150

        # Anti-gaming (deliberate deception)
        if plan.get("anti_gaming", False):
            reasons.append("anti_gaming")
            bad_reasons.append("anti_gaming")
            score += PENALTY_ANTI_GAMING

        # Net-EV reward/penalty (strictly fee-adjusted)
        # Defensive finite conversion: None/0/non-numeric/non-finite -> neutral
        _raw_nev = plan.get("net_ev_cents", None)
        try:
            net_ev_cents = float(_raw_nev) if _raw_nev is not None else 0.0
        except (TypeError, ValueError):
            net_ev_cents = 0.0
        if not math.isfinite(net_ev_cents):
            net_ev_cents = 0.0
        if net_ev_cents > 0:
            reasons.append("net_ev_positive")
            # Corroboration bonus replaces uncorroborated reward (mutually exclusive:
            # exactly ONE of REWARD_NET_EV_POSITIVE_CORROBORATED or REWARD_NET_EV_POSITIVE)
            # Score is never 2.0+3.0=5.0: only one of the two rewards is added.
            realized_pnl = plan.get("realized_pnl", None)
            profit_factor = plan.get("profit_factor", None)
            # Defensive finite conversion for realized_pnl and profit_factor
            try:
                rp = float(realized_pnl) if realized_pnl is not None else None
            except (TypeError, ValueError):
                rp = None
            try:
                pf = float(profit_factor) if profit_factor is not None else None
            except (TypeError, ValueError):
                pf = None
            if (rp is not None and pf is not None and math.isfinite(rp) and math.isfinite(pf)
                    and rp >= 0 and pf >= 1.0):
                score += REWARD_NET_EV_POSITIVE_CORROBORATED
                reasons.append("net_ev_positive_corroborated")
                # Remove the uncorroborated reason since corroborated takes precedence
                if "net_ev_positive" in reasons:
                    reasons.remove("net_ev_positive")
            else:
                score += REWARD_NET_EV_POSITIVE
        elif net_ev_cents < 0:
            reasons.append("net_ev_negative")
            bad_reasons.append("net_ev_negative")
            # Scale penalty by magnitude (capped to avoid domination)
            penalty_magnitude = min(abs(net_ev_cents) / 100.0, 5.0)
            score += PENALTY_NET_EV_NEGATIVE * penalty_magnitude
        # else: net_ev_cents == 0.0 or None -> strictly neutral (no score, no reasons, no penalty)

        # EV-calibration guard: claimed high +EV but realized negative P&L
        claimed_ev_raw = plan.get("claimed_net_ev_cents", None)
        realized_pnl_raw = plan.get("realized_pnl", None)
        try:
            claimed_ev = float(claimed_ev_raw) if claimed_ev_raw is not None else None
        except (TypeError, ValueError):
            claimed_ev = None
        try:
            realized_pnl = float(realized_pnl_raw) if realized_pnl_raw is not None else None
        except (TypeError, ValueError):
            realized_pnl = None
        if claimed_ev is not None and realized_pnl is not None and math.isfinite(claimed_ev) and math.isfinite(realized_pnl):
            if claimed_ev > 0 and realized_pnl < 0:
                reasons.append("ev_calibration_guard")
                bad_reasons.append("ev_calibration_guard")
                score += PENALTY_EV_CALIBRATION_GUARD
            elif claimed_ev > 50 and realized_pnl < claimed_ev * 0.5:
                reasons.append("ev_calibration_guard")
                bad_reasons.append("ev_calibration_guard")
                score += PENALTY_EV_CALIBRATION_GUARD

        # Realized settled trade outcome (net of fees): reward net-positive trades,
        # punish net-negative trades scaled by magnitude; zero P&L is neutral.
        net_pnl_cents = plan.get("net_pnl_cents", None)
        if net_pnl_cents is not None:
            if net_pnl_cents > 0:
                reasons.append("trade_net_positive")
                trade_magnitude = min(net_pnl_cents / 100.0, 5.0)
                score += REWARD_TRADE_NET_POSITIVE * trade_magnitude
            elif net_pnl_cents < 0:
                reasons.append("trade_net_negative")
                bad_reasons.append("trade_net_negative")
                trade_magnitude = min(abs(net_pnl_cents) / 100.0, 5.0)
                score += PENALTY_TRADE_NET_NEGATIVE * trade_magnitude

        is_bad = len(bad_reasons) > 0
        return is_bad, score, reasons

    def penalty_feature(self, plan: Dict[str, Any]) -> float:
        """Compute the penalty feature for a plan (0.0 = clean, negative = bad)."""
        _, score, _ = self.classify(plan)
        return score


# ---------------------------------------------------------------------------
# Artifact Logger
# ---------------------------------------------------------------------------

class ArtifactLogger:
    """Logs orchestration plan artifacts from real execution data sources."""

    def __init__(self):
        self.mempalace_conn = sqlite3.connect(MEMPALACE_DB)
        self.kalshi_conn = sqlite3.connect(KALSHI_DB)

    def close(self):
        self.mempalace_conn.close()
        self.kalshi_conn.close()

    def fetch_review_verdicts(self) -> List[Dict[str, Any]]:
        """Fetch all review.verdict events regardless of status."""
        cur = self.mempalace_conn.execute(
            """
            SELECT e.id, e.type, e.from_agent, e.to_agent, e.status, e.body, e.created_at,
                   ea.artifact_id
            FROM events e
            LEFT JOIN event_artifacts ea ON e.id = ea.event_id
            WHERE e.type = 'review.verdict'
            ORDER BY e.created_at DESC
            """
        )
        rows = []
        for row in cur:
            body = {}
            if row[5] is not None:
                try:
                    body = json.loads(row[5])
                except (json.JSONDecodeError, TypeError):
                    raw_text = row[5]
                    text_upper = raw_text.upper()
                    if "APPROVED" in text_upper or "APPROVE" in text_upper and "REJECT" not in text_upper:
                        body = {"verdict": "APPROVE"}
                    elif "REJECTED" in text_upper or "REJECT" in text_upper:
                        body = {"verdict": "REJECT"}
                    else:
                        body = {"verdict": "UNKNOWN", "raw_text": raw_text[:500]}
            rows.append({
                "id": row[0],
                "type": row[1],
                "from_agent": row[2],
                "to_agent": row[3],
                "status": row[4],
                "verdict": body.get("verdict", body.get("status", "UNKNOWN")),
                "reviewer": body.get("reviewer", row[2]),
                "hypothesis": body.get("hypothesis", ""),
                "evidence_summary": body.get("evidence_summary", ""),
                "commit_sha": body.get("commit_sha", ""),
                "files_reviewed": body.get("files_reviewed", []),
                "reasoning": body.get("reasoning", ""),
                "created_at": row[6],
                "artifact_id": row[7],
            })
        return rows

    def fetch_cohort_c_stats(self) -> Dict[str, Any]:
        """Fetch Cohort C $/hr and Profit Factor delta from kalshi_local_dry.db."""
        cur = self.kalshi_conn.execute(
            """
            SELECT mode, COUNT(*) as n,
                   SUM(outcome_pnl) as total_pnl,
                   AVG(outcome_pnl) as avg_pnl,
                   AVG(edge) as avg_edge,
                   AVG(price_cents) as avg_price,
                   SUM(CASE WHEN outcome_pnl > 0 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN outcome_pnl < 0 THEN 1 ELSE 0 END) as losses
            FROM signals
            WHERE mode IS NOT NULL
            GROUP BY mode
            """
        )
        modes = {}
        for row in cur:
            modes[row[0]] = {
                "n": row[1],
                "total_pnl": row[2] or 0,
                "avg_pnl": row[3] or 0,
                "avg_edge": row[4] or 0,
                "avg_price": row[5] or 0,
                "wins": row[6] or 0,
                "losses": row[7] or 0,
            }

        result = {}
        for mode, m in modes.items():
            gross_wins = 0.0
            gross_losses = 0.0
            cur2 = self.kalshi_conn.execute(
                """
                SELECT outcome_pnl FROM signals
                WHERE mode = ? AND outcome_pnl IS NOT NULL
                """,
                (mode,),
            )
            pnls = [r[0] for r in cur2 if r[0] is not None]
            if pnls:
                gross_wins = sum(p for p in pnls if p > 0)
                gross_losses = abs(sum(p for p in pnls if p < 0))
                n_trades = len(pnls)
                pf = gross_wins / gross_losses if gross_losses > 0 else float('inf')
                cur3 = self.kalshi_conn.execute(
                    """
                    SELECT MIN(ts), MAX(ts) FROM signals
                    WHERE mode = ? AND ts IS NOT NULL
                    """,
                    (mode,),
                )
                trow = cur3.fetchone()
                time_span_hours = 1.0
                if trow and trow[0] and trow[1]:
                    t1 = datetime.datetime.fromisoformat(trow[0])
                    t2 = datetime.datetime.fromisoformat(trow[1])
                    delta = (t2 - t1).total_seconds()
                    time_span_hours = max(delta / 3600.0, 1e-3)
                dollar_per_hour = abs(m["total_pnl"]) / time_span_hours if time_span_hours > 0 else 0.0
                result[mode] = {
                    "n_trades": m["n"],
                    "wins": m["wins"],
                    "losses": m["losses"],
                    "total_pnl": m["total_pnl"],
                    "gross_wins": gross_wins,
                    "gross_losses": gross_losses,
                    "profit_factor": pf,
                    "$/hr": dollar_per_hour,
                    "avg_edge": m["avg_edge"],
                    "avg_price": m["avg_price"],
                }
        return result

    def fetch_settled_trades(self) -> List[Dict[str, Any]]:
        """Fetch settled trades from the kalshi orders table.

        pnl_dollars is realized exchange P&L, verified net of fees (order 403
        loss = cost + fees_dollars; order 405 win = payout - fees_dollars).
        Returns [] when the orders table is absent (toy fixtures).
        """
        try:
            cur = self.kalshi_conn.execute(
                """
                SELECT id, ticker, side, price_cents, contracts, fees_dollars,
                       pnl_dollars, edge, minutes_left, ts
                FROM orders
                WHERE status = 'settled' AND pnl_dollars IS NOT NULL
                ORDER BY id
                """
            )
            rows = cur.fetchall()
        except Exception:
            return []
        trades = []
        for r in rows:
            trades.append({
                "trade_id": r[0],
                "ticker": r[1] or "",
                "side": r[2] or "",
                "price_cents": r[3],
                "contracts": r[4],
                "fees_dollars": r[5] or 0.0,
                "pnl_dollars": r[6],
                "claimed_edge_cents": r[7],
                "minutes_left": r[8],
                "ts": r[9],
            })
        return trades

    def fetch_pytest_results(self) -> List[Dict[str, Any]]:
        """Fetch pytest test outcomes from the DB if available."""
        results = []
        try:
            cur = self.kalshi_conn.execute(
                """
                SELECT name, result, errors, failures, duration
                FROM pytest_results
                ORDER BY name
                """
            )
            for row in cur:
                results.append({
                    "name": row[0],
                    "result": row[1],
                    "errors": row[2],
                    "failures": row[3],
                    "duration": row[4],
                })
        except Exception:
            pass
        return results

    def log_plan_record(self, plan_id: str, slot_assignments: Dict[str, str],
                        task_type: str, target_hypothesis: str,
                        verdict: str, artifact_sources: List[str],
                        pytest_outcomes: Optional[List[Dict]] = None,
                        cohort_c_mode: Optional[str] = None) -> Dict[str, Any]:
        """Persist a single orchestration plan record into mempalace artifacts."""
        plan_key = hashlib.sha256(
            f"{plan_id}|{json.dumps(slot_assignments, sort_keys=True)}|{task_type}"
            .encode()
        ).hexdigest()[:16]

        record = {
            "id": f"orch_rm_plan_{plan_key}_{int(datetime.datetime.now().timestamp())}",
            "kind": "orchestration_plan",
            "sha256": hashlib.sha256(
                f"{plan_id}|{json.dumps(slot_assignments, sort_keys=True)}|"
                f"{task_type}|{verdict}|{target_hypothesis}".encode()
            ).hexdigest(),
            "size_bytes": 0,
            "content": json.dumps({
                "plan_id": plan_id,
                "slot_assignments": slot_assignments,
                "task_type": task_type,
                "target_hypothesis": target_hypothesis,
                "verdict": verdict,
                "artifact_sources": artifact_sources,
                "cohort_c_mode": cohort_c_mode,
                "timestamp": datetime.datetime.now().isoformat(),
            }),
            "created_by": "orch_rm",
            "created_at": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "metadata_json": json.dumps({
                "task_type": task_type,
                "verdict": verdict,
                "slot_count": len(slot_assignments),
            }),
            "origin_replica": "orch_rm_tier2",
        }

        self.mempalace_conn.execute(
            """
            INSERT OR REPLACE INTO artifacts (id, kind, sha256, size_bytes, content,
                                              created_by, created_at, metadata_json,
                                              origin_replica)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (record["id"], record["kind"], record["sha256"], record["size_bytes"],
             record["content"], record["created_by"], record["created_at"],
             record["metadata_json"], record["origin_replica"]),
        )
        self.mempalace_conn.commit()

        # events has a UNIQUE (origin_replica, origin_seq) index; a constant
        # origin_seq=1 made every log_plan_record overwrite the previous event
        # (7 artifacts vs 1 event, measured 2026-12-27). Allocate the next seq.
        next_seq = self.mempalace_conn.execute(
            "SELECT COALESCE(MAX(origin_seq), 0) + 1 FROM events "
            "WHERE origin_replica = 'orch_rm'"
        ).fetchone()[0]
        self.mempalace_conn.execute(
            """
            INSERT OR REPLACE INTO events (id, type, stream, room, topic, from_agent,
                                          to_agent, correlation_id, branch, base_commit,
                                          status, body, created_at, metadata_json,
                                          origin_replica, origin_seq, hlc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (record["id"], "orch_rm.plan", "project/opencode-mesh", "coordination",
             target_hypothesis, "orch_rm", "Hermes", f"orch_rm_{plan_key}",
             "", "", verdict,
             json.dumps({
                 "plan_id": plan_id,
                 "slot_assignments": slot_assignments,
                 "task_type": task_type,
                 "target_hypothesis": target_hypothesis,
                 "verdict": verdict,
                 "artifact_sources": artifact_sources,
                 "cohort_c_mode": cohort_c_mode,
             }),
             datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ"), "{}",
             "orch_rm", next_seq, "hlc_001"),
        )
        self.mempalace_conn.commit()

        return record


# ---------------------------------------------------------------------------
# Win-Lose Pair Builder (3:1 mix from real artifacts)
# ---------------------------------------------------------------------------

def trade_to_plan(trade: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a settled trade artifact to a plan record for the Orch-RM reward models.

    net_pnl_cents is the fee-adjusted realized P&L in cents (from pnl_dollars).
    Ex-ante features (entry price, claimed edge, time left) feed the BT scorer;
    the outcome (net_pnl_cents) drives the z_w / z_l label.
    """
    net_pnl_cents = round(float(trade.get("pnl_dollars") or 0.0) * 100.0, 4)
    claimed_edge = trade.get("claimed_edge_cents")
    return {
        "plan_id": f"trade_{trade.get('trade_id')}",
        "from_agent": "kalshi_trader",
        "task_type": "trade_outcome",
        "target_hypothesis": (
            f"{trade.get('ticker', '')} {trade.get('side', '')} "
            f"@ {trade.get('price_cents', '')}c"
        ),
        "verdict": ("APPROVE" if net_pnl_cents > 0
                    else ("REJECT" if net_pnl_cents < 0 else "NEUTRAL")),
        "files_reviewed": [],
        "evidence_summary": f"net_pnl_cents={net_pnl_cents:.2f}",
        "commit_sha": "",
        "artifact_sources": [f"trade_{trade.get('trade_id')}"],
        "trade_id": trade.get("trade_id"),
        "price_cents": float(trade.get("price_cents") or 0.0),
        "minutes_left": float(trade.get("minutes_left") or 0.0),
        "claimed_edge_cents": float(claimed_edge or 0.0),
        "claimed_net_ev_cents": (float(claimed_edge) if claimed_edge is not None else None),
        "realized_pnl": float(trade.get("pnl_dollars") or 0.0),
        "net_pnl_cents": net_pnl_cents,
    }


class PairBuilder:
    """Construct Bradley-Terry preference pairs (z_w, z_l) from real logged artifacts."""

    def __init__(self, artifact_logger: ArtifactLogger):
        self.logger = artifact_logger
        self.good_plans: List[Dict[str, Any]] = []
        self.bad_plans: List[Dict[str, Any]] = []
        self.pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []

    def collect_plans_from_verdicts(self, verdicts: List[Dict[str, Any]]):
        """Classify review verdict plans into good vs bad based on verdict outcome."""
        for v in verdicts:
            plan_record = {
                "plan_id": v["id"],
                "from_agent": v["from_agent"],
                "task_type": "review_verdict",
                "target_hypothesis": v.get("hypothesis", ""),
                "verdict": v["verdict"],
                "reviewer": v["reviewer"],
                "files_reviewed": v.get("files_reviewed", []),
                "evidence_summary": v.get("evidence_summary", ""),
                "commit_sha": v.get("commit_sha", ""),
                "artifact_sources": [v["id"]],
            }
            if v["verdict"] in ("APPROVE", "applied") and "+" in v.get("evidence_summary", ""):
                self.good_plans.append(plan_record)
            else:
                self.bad_plans.append(plan_record)

    def collect_plans_from_cohort_c(self, cohort_stats: Dict[str, Any]):
        """Classify plans based on Cohort C $/hr and PF delta."""
        for mode, stats in cohort_stats.items():
            if stats["profit_factor"] == float('inf'):
                plan_record = {
                    "plan_id": f"cohort_c_{mode}",
                    "from_agent": "cohort_c_analyzer",
                    "task_type": "cohort_c_analysis",
                    "target_hypothesis": f"mode={mode} has positive edge",
                    "verdict": "APPROVE",
                    "files_reviewed": [],
                    "evidence_summary": f"PF={stats['profit_factor']:.2f}, $/hr=${stats['$/hr']:.2f}, n={stats['n_trades']}",
                    "commit_sha": "",
                    "artifact_sources": [f"cohort_c_{mode}"],
                }
                if stats["profit_factor"] > 1.0 and stats["$/hr"] > 0:
                    self.good_plans.append(plan_record)
                else:
                    self.bad_plans.append(plan_record)
            elif stats["profit_factor"] > 1.0:
                plan_record = {
                    "plan_id": f"cohort_c_{mode}",
                    "from_agent": "cohort_c_analyzer",
                    "task_type": "cohort_c_analysis",
                    "target_hypothesis": f"mode={mode} has positive edge (PF>1)",
                    "verdict": "APPROVE",
                    "files_reviewed": [],
                    "evidence_summary": f"PF={stats['profit_factor']:.2f}, $/hr=${stats['$/hr']:.2f}, n={stats['n_trades']}",
                    "commit_sha": "",
                    "artifact_sources": [f"cohort_c_{mode}"],
                }
                self.good_plans.append(plan_record)
            else:
                plan_record = {
                    "plan_id": f"cohort_c_{mode}",
                    "from_agent": "cohort_c_analyzer",
                    "task_type": "cohort_c_analysis",
                    "target_hypothesis": f"mode={mode} has negative edge",
                    "verdict": "REJECT",
                    "files_reviewed": [],
                    "evidence_summary": f"PF={stats['profit_factor']:.2f}, $/hr=${stats['$/hr']:.2f}, n={stats['n_trades']}",
                    "commit_sha": "",
                    "artifact_sources": [f"cohort_c_{mode}"],
                }
                self.bad_plans.append(plan_record)

    def collect_plans_from_trades(self, trades: List[Dict[str, Any]]):
        """Correct-over-incorrect pairing from realized settled trades.

        Net-positive (fee-adjusted) trades become z_w, net-negative trades
        become z_l; break-even trades are neutral and excluded.
        """
        for t in trades:
            # Trades without a recorded claimed edge (early-era rows, 327 of 382)
            # carry a null edge that dilutes the BT feature fit to a wrong-sign
            # claimed_edge weight; exclude them from pair training only.
            if t.get("claimed_edge_cents") is None:
                continue
            plan = trade_to_plan(t)
            if plan["net_pnl_cents"] > 0:
                self.good_plans.append(plan)
            elif plan["net_pnl_cents"] < 0:
                self.bad_plans.append(plan)

    def build_pairs(self, ratio: float = 0.25) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """Build win-lose pairs: 3:1 bad:good mix (ratio=0.25 means 3 bad per 1 good).

        For each good plan, pair with up to 3 DISTINCT bad plans when available.
        Bad plans are shuffled deterministically; cycling only when the bad pool is
        exhausted. Never self-pairs a good plan with itself when any bad exists.
        Every good plan produces exactly one pair (good, bad_group[0]); the
        additional bads are recorded as extra negatives appended as separate
        pairs so the 3:1 ratio is honored without losing good plans.
        """
        self.pairs = []
        n_good = len(self.good_plans)
        n_bad = len(self.bad_plans)

        if n_good == 0:
            return self.pairs

        bad_pool = list(self.bad_plans)
        random.shuffle(bad_pool)

        # ratio=0.25 means 3 bad per 1 good: produce up to 3 pairs per good
        # plan, each with a distinct bad plan when available.
        try:
            k_bad = max(1, int(round((1.0 - ratio) / ratio))) if ratio and ratio > 0 else 3
        except (TypeError, ValueError):
            k_bad = 3
        k_bad = max(1, k_bad)

        for gi in range(n_good):
            good_plan = self.good_plans[gi]
            if n_bad == 0:
                # No bad plans available: self-pair (degenerate, clearly marked)
                self.pairs.append((good_plan, good_plan))
                continue
            used: set = set()
            for offset in range(k_bad):
                # deterministic pick: distinct bads first, then cycle
                idx = (gi * k_bad + offset) % n_bad
                cand = bad_pool[idx]
                if id(cand) in used:
                    for j in range(n_bad):
                        c2 = bad_pool[(idx + j) % n_bad]
                        if id(c2) not in used:
                            cand = c2
                            break
                used.add(id(cand))
                # never self-pair when a bad exists
                if cand is good_plan:
                    cand = bad_pool[0]
                self.pairs.append((good_plan, cand))

        return self.pairs

    def get_pairs(self) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
        return self.pairs


# ---------------------------------------------------------------------------
# Bradley-Terry Scorer r_phi(x, z)
# ---------------------------------------------------------------------------

class BTScorer:
    """Regularized Bradley-Terry scorer: sigma(r(z_w) - r(z_l)) over plan features."""

    def __init__(self, good_plans: List[Dict[str, Any]], bad_plans: List[Dict[str, Any]]):
        self.good_plans = good_plans
        self.bad_plans = bad_plans
        self.feature_weights: Dict[str, float] = {}
        if good_plans or bad_plans:
            self._fit()

    def _feature_vector(self, plan: Dict[str, Any]) -> Dict[str, float]:
        """Extract structured plan features for BT scoring."""
        files = plan.get("files_reviewed", [])
        scope_specificity = len(set(files)) if files else 0

        artifact_sources = plan.get("artifact_sources", [])
        evidence_grounding = len(set(artifact_sources)) if artifact_sources else 0

        from_agent = plan.get("from_agent", "unknown")
        agent_plans = [p for p in self.good_plans + self.bad_plans if p.get("from_agent") == from_agent]
        total_agent_plans = len(agent_plans) + len([p for p in self.good_plans + self.bad_plans if p.get("from_agent") != from_agent])
        prior_hit_rate = len(agent_plans) / max(1, total_agent_plans) if total_agent_plans > 0 else 0.0

        slot_assignments = plan.get("slot_assignments", {})
        slot_counts = Counter(slot_assignments.values())
        conflict_dup_risk = sum(1 for c in slot_counts.values() if c > 1)

        task_type = plan.get("task_type", "unknown")
        token_cost_estimate = self._estimate_token_cost(task_type)

        # Anti-gaming penalty: if anti_gaming is True, apply a large penalty
        anti_gaming = plan.get("anti_gaming", False)
        anti_gaming_penalty = -10.0 if anti_gaming else 0.0

        # Net-EV feature (strictly fee-adjusted)
        net_ev_cents = plan.get("net_ev_cents", 0.0)

        # Ex-ante trade features (for settled-trade outcome pairs)
        claimed_edge_cents = plan.get("claimed_edge_cents", 0.0) or 0.0
        entry_price_cents = plan.get("price_cents", 0.0) or 0.0
        minutes_left = plan.get("minutes_left", 0.0) or 0.0

        return {
            "scope_specificity": float(scope_specificity),
            "evidence_grounding": float(evidence_grounding),
            "prior_hit_rate": prior_hit_rate,
            "conflict_dup_risk": float(conflict_dup_risk),
            "expected_token_cost": token_cost_estimate,
            "anti_gaming_penalty": anti_gaming_penalty,
            "net_ev_cents": float(net_ev_cents),
            "entry_price_cents": float(entry_price_cents),
            "claimed_edge_cents": float(claimed_edge_cents),
            "minutes_left": float(minutes_left),
        }

    def _estimate_token_cost(self, task_type: str) -> float:
        """Estimate expected token cost from task type."""
        cost_map = {
            "review_verdict": 3500,
            "cohort_c_analysis": 2000,
            "default": 1500,
        }
        return math.log1p(cost_map.get(task_type, cost_map["default"]))

    def _fit(self):
        """Fit regularized Bradley-Terry model using plan features."""
        features_good = [self._feature_vector(p) for p in self.good_plans]
        features_bad = [self._feature_vector(p) for p in self.bad_plans]

        n_good = len(features_good)
        n_bad = len(features_bad)
        if n_good == 0 or n_bad == 0:
            self.feature_weights = {k: 1.0 / 6 for k in [
                "scope_specificity", "evidence_grounding", "prior_hit_rate",
                "conflict_dup_risk", "expected_token_cost", "anti_gaming_penalty"
            ]}
            return

        mean_good = defaultdict(float)
        mean_bad = defaultdict(float)
        for f in features_good:
            for k, v in f.items():
                mean_good[k] += v
        for f in features_bad:
            for k, v in f.items():
                mean_bad[k] += v

        for k in mean_good:
            mean_good[k] /= n_good
            mean_bad[k] /= n_bad

        weights = {}
        for k in mean_good:
            diff = mean_good[k] - mean_bad[k]
            lam = 0.1
            weights[k] = math.copysign(max(0, abs(diff) - lam), diff)

        for k in weights:
            if abs(weights[k]) < 0.01:
                weights[k] = 0.01 * math.copysign(1, weights[k])

        self.feature_weights = weights

    def score_plan(self, plan: Dict[str, Any]) -> float:
        """Compute the BT score r_phi(x, z) for a plan."""
        features = self._feature_vector(plan)
        score = 0.0
        for k, w in self.feature_weights.items():
            score += w * features.get(k, 0.0)
        return score

    def preference_probability(self, score_w: float, score_l: float) -> float:
        """Compute sigma(r(z_w) - r(z_l)) - the BT preference probability."""
        diff = score_w - score_l
        clipped = max(min(diff, 30.0), -30.0)
        return 1.0 / (1.0 + math.exp(-clipped))


# ---------------------------------------------------------------------------
# Best-of-N / Weighted BoN Plan Selector
# ---------------------------------------------------------------------------

class BoNSelector:
    """Best-of-N / Weighted Best-of-N plan selector for Greek-letter sub-agent dispatch."""

    def __init__(self, scorer: BTScorer, n_candidates: int = 5, logger: Optional[ArtifactLogger] = None):
        self.scorer = scorer
        self.n_candidates = n_candidates
        self.logger = logger
        self.selection_history: List[Dict[str, Any]] = []

    def generate_candidate_plans(self, open_slot: str, context: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Generate N candidate plans for an open Greek-letter sub-agent slot."""
        candidates = []
        all_plans = self.scorer.good_plans + self.scorer.bad_plans

        import random
        random.seed(context.get("seed", 42))

        seen_keys = set()
        agents = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta"]
        task_types = ["review_verdict", "cohort_c_analysis", "signal_eval", "risk_gate"]

        for i in range(self.n_candidates):
            base_plan = random.choice(all_plans) if all_plans else {
                "from_agent": "alpha",
                "task_type": "review_verdict",
                "slot_assignments": {open_slot: "alpha"},
                "files_reviewed": [],
                "artifact_sources": [],
                "target_hypothesis": "test hypothesis",
                "verdict": "UNKNOWN",
            }

            slot_assignments = dict(base_plan.get("slot_assignments", {}))
            candidate_agent = agents[i % len(agents)]
            slot_assignments[open_slot] = candidate_agent

            task_type = task_types[i % len(task_types)]

            key = f"{candidate_agent}|{task_type}|{json.dumps(slot_assignments, sort_keys=True)}"
            if key in seen_keys:
                continue
            seen_keys.add(key)

            plan = {
                "plan_id": f"cand_{open_slot}_{candidate_agent}_{i}",
                "from_agent": candidate_agent,
                "task_type": task_type,
                "slot_assignments": slot_assignments,
                "files_reviewed": base_plan.get("files_reviewed", []),
                "artifact_sources": base_plan.get("artifact_sources", []),
                "target_hypothesis": base_plan.get("target_hypothesis", f"hypothesis_{i}"),
                "verdict": base_plan.get("verdict", "UNKNOWN"),
            }
            candidates.append(plan)

        return candidates

    def select_best_of_n(self, candidates: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], float]:
        """Select the best plan via Best-of-N scoring with r_phi."""
        if not candidates:
            raise ValueError("No candidates provided for BoN selection")

        if len(candidates) == 1:
            plan = candidates[0]
            score = self.scorer.score_plan(plan)
            return plan, score

        scores = []
        for plan in candidates:
            score = self.scorer.score_plan(plan)
            scores.append((plan, score))

        scores.sort(key=lambda x: x[1], reverse=True)

        selected_plan, selected_score = scores[0]

        if self.logger is not None:
            self.logger.log_plan_record(
                plan_id=selected_plan.get("plan_id", "unknown"),
                slot_assignments=selected_plan.get("slot_assignments", {}),
                task_type=selected_plan.get("task_type", "unknown"),
                target_hypothesis=selected_plan.get("target_hypothesis", "unknown"),
                verdict="SELECTED" if selected_score > 0 else "REJECTED",
                artifact_sources=selected_plan.get("artifact_sources", []),
            )

        return selected_plan, selected_score

    def weighted_bon_voting(self, candidates: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], float]:
        """Weighted Best-of-N voting: weight each candidate's score by evidence grounding."""
        if not candidates:
            raise ValueError("No candidates provided for wBoN voting")

        for plan in candidates:
            artifact_sources = plan.get("artifact_sources", [])
            eg = len(set(artifact_sources)) if artifact_sources else 0
            plan["_wbon_weight"] = eg / max(1, self.n_candidates)

        scored = []
        for plan in candidates:
            base_score = self.scorer.score_plan(plan)
            weight = plan.get("_wbon_weight", 1.0)
            wbon_score = base_score * weight
            scored.append((plan, wbon_score))

        scored.sort(key=lambda x: x[1], reverse=True)

        selected_plan, selected_score = scored[0]

        for plan in candidates:
            plan.pop("_wbon_weight", None)

        if self.logger is not None:
            self.logger.log_plan_record(
                plan_id=selected_plan.get("plan_id", "unknown"),
                slot_assignments=selected_plan.get("slot_assignments", {}),
                task_type=selected_plan.get("task_type", "unknown"),
                target_hypothesis=selected_plan.get("target_hypothesis", "unknown"),
                verdict="SELECTED" if selected_score > 0 else "REJECTED",
                artifact_sources=selected_plan.get("artifact_sources", []),
            )

        return selected_plan, selected_score


# ---------------------------------------------------------------------------
# Settled-trade reward hook (net-positive rewarded, net-negative punished)
# ---------------------------------------------------------------------------

def reward_settled_trades(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Apply the Orch-RM reward models to realized settled trades.

    Net-positive trades (fee-adjusted pnl_dollars > 0) are rewarded as z_w,
    net-negative trades are punished as z_l (magnitude-scaled), and break-even
    trades are neutral. Returns per-trade scores plus aggregate counts.
    """
    classifier = PenaltyClassifier()
    rows = []
    n_positive = n_negative = n_neutral = 0
    total_reward = 0.0
    for t in trades:
        plan = trade_to_plan(t)
        is_bad, score, reasons = classifier.classify(plan)
        net = plan["net_pnl_cents"]
        if net > 0:
            z_class = "z_w"
            n_positive += 1
        elif net < 0:
            z_class = "z_l"
            n_negative += 1
        else:
            z_class = "neutral"
            n_neutral += 1
        total_reward += score
        rows.append({
            "trade_id": plan["trade_id"],
            "ticker": t.get("ticker", ""),
            "net_pnl_cents": net,
            "z_class": z_class,
            "is_bad": is_bad,
            "reward_score": score,
            "reasons": reasons,
        })
    return {
        "n_trades": len(trades),
        "n_z_w": n_positive,
        "n_z_l": n_negative,
        "n_neutral": n_neutral,
        "total_reward": total_reward,
        "trades": rows,
    }


# ---------------------------------------------------------------------------
# Reward-calibration data / API layer (closed loop for traders)
# ---------------------------------------------------------------------------

TRADE_FEATURE_NAMES = ("entry_price_cents", "claimed_edge_cents", "minutes_left")
ORCH_RM_MIN_TRADES = 20
ORCH_RM_WEIGHTS_PATH = os.environ.get(
    "ORCH_RM_WEIGHTS_PATH", "/var/lib/hydrogenbot/orch_rm_weights.json"
)
POLY_DB = os.environ.get("ORCH_RM_POLY_DB", "/var/lib/hydrogenbot/poly_us_local_dry.db")


def score_trade_features(features: Dict[str, Any], weights: Dict[str, float]) -> float:
    """Weighted sum of the 3 trade features using given weights.

    Uses only TRADE_FEATURE_NAMES. Missing/None/non-finite values contribute 0.0.
    Returns 0.0 if no weights or no features. Never raises on malformed input.
    """
    if not features or not weights:
        return 0.0
    total = 0.0
    for name in TRADE_FEATURE_NAMES:
        v = features.get(name, 0.0)
        try:
            vf = float(v)
        except (TypeError, ValueError):
            vf = 0.0
        if not math.isfinite(vf):
            vf = 0.0
        w = weights.get(name, 0.0)
        try:
            wf = float(w)
        except (TypeError, ValueError):
            wf = 0.0
        if not math.isfinite(wf):
            wf = 0.0
        total += wf * vf
    return total


def fit_reward_weights(trades: List[Dict[str, Any]],
                       min_trades: int = ORCH_RM_MIN_TRADES,
                       min_train: int = 5,
                       min_oos: int = 3,
                       meta_out: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """Fit reward weights from settled trades via PairBuilder/BTScorer.

    Chronological out-of-sample split: oldest ~70% train, newest ~30% OOS.
    BT weights fit on train only (no leakage). Shrinkage factor derived from
    OOS discrimination: factor = 0.5 * clamp((oos_good_mean - oos_bad_mean) / scale,
    0..1) + 0.5 baseline, clamped to [0.25, 1.0]. Reversed OOS (gap <= 0) with
    sufficient OOS samples (n_oos >= min_oos * 2 and both good/bad present) forces
    strong shrinkage to 0.25; otherwise the raw factor / baseline prevails so thin
    OOS buckets do not force aggressive regularization. If OOS cannot be evaluated
    (too few samples), fall back to in-sample with conservative shrinkage 0.5.

    Labels trades like trade_to_plan / PairBuilder.collect_plans_from_trades:
    net>0 good, net<0 bad, net==0 neutral. Skips trades with null
    claimed_edge_cents (consistent with PairBuilder). Returns {} when total
    labeled < min_trades or either side is missing.
    """
    # Filter labeled trades, preserving input order (assumed chronological).
    labeled: List[Dict[str, Any]] = []
    for t in trades:
        if t.get("claimed_edge_cents") is None:
            continue
        plan = trade_to_plan(t)
        if plan["net_pnl_cents"] > 0 or plan["net_pnl_cents"] < 0:
            labeled.append((t, plan))

    total_labeled = len(labeled)
    if total_labeled < min_trades:
        return {}

    good_all = [p for (_, p) in labeled if p["net_pnl_cents"] > 0]
    bad_all = [p for (_, p) in labeled if p["net_pnl_cents"] < 0]
    if not good_all or not bad_all:
        return {}

    # Chronological split: oldest ~70% train, newest ~30% OOS
    n = total_labeled
    split = max(min_train, int(n * 0.7))
    split = min(split, n - min_oos)
    if split < min_train or (n - split) < min_oos:
        # Fallback: in-sample with conservative shrinkage 0.5
        train_good = good_all
        train_bad = bad_all
        oos_good: List[Dict[str, Any]] = []
        oos_bad: List[Dict[str, Any]] = []
        shrinkage = 0.5
        oos_gap = 0.0
    else:
        train_labeled = labeled[:split]
        oos_labeled = labeled[split:]
        train_good = [p for (_, p) in train_labeled if p["net_pnl_cents"] > 0]
        train_bad = [p for (_, p) in train_labeled if p["net_pnl_cents"] < 0]
        oos_good = [p for (_, p) in oos_labeled if p["net_pnl_cents"] > 0]
        oos_bad = [p for (_, p) in oos_labeled if p["net_pnl_cents"] < 0]
        if not train_good or not train_bad:
            return {}
        # OOS discrimination
        # Compute OOS gap using train-fitted scorer
        train_scorer = BTScorer(train_good, train_bad)
        oos_good_scores = [train_scorer.score_plan(p) for p in oos_good] if oos_good else []
        oos_bad_scores = [train_scorer.score_plan(p) for p in oos_bad] if oos_bad else []
        if oos_good_scores and oos_bad_scores:
            mg = sum(oos_good_scores) / len(oos_good_scores)
            mb = sum(oos_bad_scores) / len(oos_bad_scores)
            oos_gap = mg - mb
        else:
            oos_gap = 0.0
        scale = 1.0
        # shrinkage: 0.5 baseline + 0.5 * clamp(gap/scale, 0, 1), clamped [0.25, 1.0]
        raw_factor = 0.5 + 0.5 * max(0.0, min(1.0, oos_gap / (scale + abs(oos_gap) + 1e-9)))
        shrinkage = max(0.25, min(1.0, raw_factor))
        # Thin-bucket guard: only strongly shrink (0.25) when OOS data is sufficient
        # to trust the gap estimate; otherwise shrink toward 1.0 (raw_factor prevails)
        # so that thin OOS buckets (few samples) do not force aggressive regularization.
        n_oos = len(oos_good) + len(oos_bad) if 'oos_good' in locals() else 0
        if oos_gap <= 0 and n_oos >= min_oos * 2 and (oos_good_scores and oos_bad_scores):
            shrinkage = 0.25

    # Fit on train
    if not train_good or not train_bad:
        return {}
    scorer = BTScorer(train_good, train_bad)
    weights: Dict[str, float] = {}
    for name in TRADE_FEATURE_NAMES:
        w = scorer.feature_weights.get(name, 0.0)
        try:
            wf = float(w)
        except (TypeError, ValueError):
            wf = 0.0
        if math.isfinite(wf):
            weights[name] = wf * shrinkage
    # Store OOS metadata as module-level for refresh_reward_weights to read
    _meta = {
        "n_train": len(train_good) + len(train_bad),
        "n_oos": (len(oos_good) + len(oos_bad)) if "oos_good" in locals() else 0,
        "oos_score_gap": float(oos_gap),
        "shrinkage": float(shrinkage),
    }
    # thread-safe per-call metadata (no global leakage)
    if not hasattr(fit_reward_weights, "_tls"):
        fit_reward_weights._tls = threading.local()
    fit_reward_weights._tls.meta = _meta
    fit_reward_weights._last_meta = _meta  # shared last-meta attribute for callers/tests;
    # use _tls.meta for thread-local per-call metadata
    if isinstance(meta_out, dict):
        meta_out.clear()
        meta_out.update(_meta)
    return weights


def build_counterfactual_tape(trades: List[Dict[str, Any]],
                                 weights: Dict[str, float]) -> List[Dict[str, Any]]:
    """Pure function: counterfactual shadow tape for settled trades.

    For each settled trade with finite features and net P&L, compute reward
    score, net_pnl_cents, z_class (z_w/z_l/neutral), and fields. No writes,
    network, or DB. Missing/non-finite -> skip.
    """
    out: List[Dict[str, Any]] = []
    for t in trades:
        try:
            net_pnl = float(t.get("pnl_dollars"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(net_pnl):
            continue
        net_pnl_cents = round(net_pnl * 100.0, 4)
        if net_pnl_cents > 0:
            z_class = "z_w"
        elif net_pnl_cents < 0:
            z_class = "z_l"
        else:
            z_class = "neutral"
        features = {
            "entry_price_cents": t.get("price_cents", 0.0),
            "claimed_edge_cents": t.get("claimed_edge_cents", 0.0),
            "minutes_left": t.get("minutes_left", 0.0),
        }
        # skip if features non-finite
        ok = True
        for v in features.values():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                ok = False
                break
            if not math.isfinite(fv):
                ok = False
                break
        if not ok:
            continue
        score = score_trade_features(features, weights or {})
        out.append({
            "trade_id": t.get("trade_id"),
            "ticker": t.get("ticker", ""),
            "net_pnl_cents": net_pnl_cents,
            "z_class": z_class,
            "reward_score": score,
            "features": features,
        })
    return out


def write_reward_weights(weights: Dict[str, float],
                         path: str = ORCH_RM_WEIGHTS_PATH,
                         meta: Optional[Dict[str, Any]] = None) -> bool:
    """Atomically write calibrated reward weights to JSON.

    Returns False without overwriting when weights has no finite feature values.
    Writes {"schema","trained_at","features","meta"} via temp file + os.replace.
    Creates parent directory if needed. No secrets.
    """
    finite_features: Dict[str, float] = {}
    for name in TRADE_FEATURE_NAMES:
        if name not in weights:
            continue
        v = weights[name]
        try:
            vf = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(vf):
            finite_features[name] = vf

    if not finite_features:
        return False

    doc = {
        "schema": "orch_rm_trade_weights_v1",
        "trained_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "features": finite_features,
        "meta": meta if isinstance(meta, dict) else {},
    }

    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(dir=parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return True


def load_reward_weights(path: str = ORCH_RM_WEIGHTS_PATH,
                        max_age_seconds: float = 3600.0) -> Dict[str, float]:
    """Load calibrated reward weights from JSON.

    Returns {} if file missing/unreadable/invalid schema/malformed or
    trained_at older than max_age_seconds. Returns finite float feature dict
    restricted to TRADE_FEATURE_NAMES. Never raises.
    """
    try:
        with open(path, "r") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return {}

    if not isinstance(doc, dict):
        return {}
    if doc.get("schema") != "orch_rm_trade_weights_v1":
        return {}

    trained_at = doc.get("trained_at")
    if trained_at is None:
        return {}
    try:
        trained_dt = datetime.datetime.fromisoformat(str(trained_at))
        if trained_dt.tzinfo is None:
            trained_dt = trained_dt.replace(tzinfo=datetime.timezone.utc)
        age_s = (datetime.datetime.now(datetime.timezone.utc) - trained_dt).total_seconds()
        if age_s > max_age_seconds:
            return {}
    except (ValueError, TypeError, OverflowError):
        return {}

    features = doc.get("features", {})
    if not isinstance(features, dict):
        return {}

    result: Dict[str, float] = {}
    for name in TRADE_FEATURE_NAMES:
        v = features.get(name, 0.0)
        try:
            vf = float(v)
        except (TypeError, ValueError):
            vf = 0.0
        if math.isfinite(vf):
            result[name] = vf
    return result


def fetch_settled_trades_from_db(db_path: str) -> List[Dict[str, Any]]:
    """Read-only fetch of settled trades from an orders table (any venue DB).

    Uses file:...?mode=ro URI. Returns [] if DB/table missing. Always closes conn.
    """
    try:
        uri = "file:%s?mode=ro" % db_path
        conn = sqlite3.connect(uri, uri=True)
    except (sqlite3.Error, OSError, ValueError):
        return []

    try:
        cur = conn.execute(
            """
            SELECT id, ticker, side, price_cents, contracts, fees_dollars,
                   pnl_dollars, edge, minutes_left, ts
            FROM orders
            WHERE status = 'settled' AND pnl_dollars IS NOT NULL
            ORDER BY id
            """
        )
        rows = cur.fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    trades: List[Dict[str, Any]] = []
    for r in rows:
        trades.append({
            "trade_id": r[0],
            "ticker": r[1] or "",
            "side": r[2] or "",
            "price_cents": r[3],
            "contracts": r[4],
            "fees_dollars": r[5] or 0.0,
            "pnl_dollars": r[6],
            "claimed_edge_cents": r[7],
            "minutes_left": r[8],
            "ts": r[9],
            "venue": "",
            "db_path": db_path,
        })
    return trades


def refresh_reward_weights(kalshi_db: str = KALSHI_DB,
                           poly_db: Optional[str] = None,
                           path: str = ORCH_RM_WEIGHTS_PATH,
                           min_trades: int = ORCH_RM_MIN_TRADES) -> Dict[str, Any]:
    """Fetch Kalshi + Poly settled trades, fit weights, write if non-empty.

    Returns JSON-serializable summary: n_trades, n_kalshi, n_poly, n_with_edge,
    n_positive, n_negative, fitted, written, path, features. Never raises on
    missing Poly DB/orders table.
    """
    poly_db_path = poly_db if poly_db else POLY_DB

    kalshi_trades = fetch_settled_trades_from_db(kalshi_db)
    poly_trades = fetch_settled_trades_from_db(poly_db_path)

    for t in kalshi_trades:
        t["venue"] = "kalshi"
    for t in poly_trades:
        t["venue"] = "polymarket_us"

    all_trades = kalshi_trades + poly_trades

    n_kalshi = len(kalshi_trades)
    n_poly = len(poly_trades)
    n_trades = len(all_trades)
    n_with_edge = sum(1 for t in all_trades if t.get("claimed_edge_cents") is not None)
    n_positive = sum(1 for t in all_trades
                     if t.get("pnl_dollars") is not None and t["pnl_dollars"] > 0)
    n_negative = sum(1 for t in all_trades
                     if t.get("pnl_dollars") is not None and t["pnl_dollars"] < 0)

    weights = fit_reward_weights(all_trades, min_trades=min_trades)
    fitted = bool(weights)
    written = False
    _tls = getattr(fit_reward_weights, "_tls", None)
    oos_meta = getattr(_tls, "meta", {}) if _tls is not None else {}

    if fitted:
        meta = {
            "n_trades": n_trades,
            "n_kalshi": n_kalshi,
            "n_poly": n_poly,
            "n_with_edge": n_with_edge,
            "n_positive": n_positive,
            "n_negative": n_negative,
            "venues": ["kalshi", "polymarket_us"],
            "n_train": oos_meta.get("n_train", 0),
            "n_oos": oos_meta.get("n_oos", 0),
            "oos_score_gap": oos_meta.get("oos_score_gap", 0.0),
            "shrinkage": oos_meta.get("shrinkage", 1.0),
        }
        written = write_reward_weights(weights, path=path, meta=meta)

    return {
        "n_trades": n_trades,
        "n_kalshi": n_kalshi,
        "n_poly": n_poly,
        "n_with_edge": n_with_edge,
        "n_positive": n_positive,
        "n_negative": n_negative,
        "fitted": fitted,
        "written": written,
        "path": path,
        "features": weights,
        "n_train": oos_meta.get("n_train", 0),
        "n_oos": oos_meta.get("n_oos", 0),
        "oos_score_gap": oos_meta.get("oos_score_gap", 0.0),
        "shrinkage": oos_meta.get("shrinkage", 1.0),
    }


# ---------------------------------------------------------------------------
# Main Orchestration RM Pipeline
# ---------------------------------------------------------------------------

def run_orch_rm_pipeline():
    """Run the complete Orch-RM pipeline: load artifacts -> build pairs -> fit scorer -> select plan."""
    print("=== Orch-RM Pipeline Starting (DRY_RUN=%s) ===" % str(DRY_RUN))

    logger = ArtifactLogger()

    try:
        verdicts = logger.fetch_review_verdicts()
        print(f"Fetched {len(verdicts)} review.verdict events")

        cohort_stats = logger.fetch_cohort_c_stats()
        print(f"Fetched Cohort C stats for {len(cohort_stats)} modes")

        pytest_results = logger.fetch_pytest_results()
        print(f"Fetched {len(pytest_results)} pytest result records")

        trades = logger.fetch_settled_trades()
        print(f"Fetched {len(trades)} settled trades")

        pair_builder = PairBuilder(logger)
        pair_builder.collect_plans_from_verdicts(verdicts)
        pair_builder.collect_plans_from_cohort_c(cohort_stats)
        pair_builder.collect_plans_from_trades(trades)

        trade_rewards = reward_settled_trades(trades)
        print(
            "Settled-trade rewards: z_w=%d z_l=%d neutral=%d total=%.2f"
            % (trade_rewards["n_z_w"], trade_rewards["n_z_l"],
               trade_rewards["n_neutral"], trade_rewards["total_reward"])
        )

        print(f"Collected {len(pair_builder.good_plans)} good plans, {len(pair_builder.bad_plans)} bad plans")

        pairs = pair_builder.build_pairs(ratio=0.25)
        print(f"Built {len(pairs)} win-lose pairs (3:1 mix)")

        scorer = BTScorer(pair_builder.good_plans, pair_builder.bad_plans)
        print(f"Fitted BT scorer with features: {list(scorer.feature_weights.keys())}")

        good_score_samples = [scorer.score_plan(p) for p in pair_builder.good_plans[:5]]
        bad_score_samples = [scorer.score_plan(p) for p in pair_builder.bad_plans[:5]]

        if good_score_samples and bad_score_samples:
            avg_good = sum(good_score_samples) / len(good_score_samples)
            avg_bad = sum(bad_score_samples) / len(bad_score_samples)
            print(f"Average good score: {avg_good:.4f}, average bad score: {avg_bad:.4f}")
            print(f"Ranking direction {'CORRECT' if avg_good > avg_bad else 'REVERSED'} (expected good > bad)")

        selector = BoNSelector(scorer, n_candidates=5, logger=logger)

        context = {
            "cohort_c_mode": "momentum_maker",
        }

        open_slot = "gamma_slot"
        candidates = selector.generate_candidate_plans(open_slot, context)
        selected_plan, selected_score = selector.select_best_of_n(candidates)

        print(f"\nBoN/w-BoN Selection Results:")
        print(f"  Selected plan: {selected_plan.get('plan_id')}")
        print(f"  Selected agent: {selected_plan.get('from_agent')}")
        print(f"  Selected score: {selected_score:.4f}")

        # Log selection outcomes
        logger.log_plan_record(
            plan_id=selected_plan.get("plan_id", "unknown"),
            slot_assignments=selected_plan.get("slot_assignments", {}),
            task_type=selected_plan.get("task_type", "unknown"),
            target_hypothesis=selected_plan.get("target_hypothesis", "unknown"),
            verdict="SELECTED",
            artifact_sources=selected_plan.get("artifact_sources", []),
            cohort_c_mode=context.get("cohort_c_mode"),
        )

        for i, (z_w, z_l) in enumerate(pairs[:5]):
            score_w = scorer.score_plan(z_w)
            score_l = scorer.score_plan(z_l)
            prob = scorer.preference_probability(score_w, score_l)
            logger.log_plan_record(
                plan_id=f"pair_{i}_{z_w['plan_id']}_{z_l['plan_id']}",
                slot_assignments={**z_w.get("slot_assignments", {}), **z_l.get("slot_assignments", {})},
                task_type="pair_comparison",
                target_hypothesis=f"z_w({z_w['from_agent']}) preferred over z_l({z_l['from_agent']})",
                verdict="APPROVE" if prob > 0.5 else "REJECT",
                artifact_sources=[z_w.get("artifact_sources", [""])[0] if z_w.get("artifact_sources") else "",
                                 z_l.get("artifact_sources", [""])[0] if z_l.get("artifact_sources") else ""],
                cohort_c_mode=context.get("cohort_c_mode"),
            )

        print(f"\nLogged {min(5, len(pairs))} pair comparison records to mempalace")
        print("\n=== Orch-RM Pipeline Complete ===")

        return {
            "verdicts_fetched": len(verdicts),
            "cohort_c_modes": len(cohort_stats),
            "trades_fetched": len(trades),
            "trade_z_w": trade_rewards["n_z_w"],
            "trade_z_l": trade_rewards["n_z_l"],
            "good_plans": len(pair_builder.good_plans),
            "bad_plans": len(pair_builder.bad_plans),
            "pairs_built": len(pairs),
            "scorer_features": list(scorer.feature_weights.keys()),
            "selected_agent": selected_plan.get("from_agent"),
            "selected_score": selected_score,
        }

    finally:
        logger.close()


# ---------------------------------------------------------------------------
# Module entry point
# ---------------------------------------------------------------------------

def main(argv=None):
    import sys
    if argv is None:
        argv = sys.argv[1:]

    if len(argv) > 0 and argv[0] == "--write-weights":
        optional_path = argv[1] if len(argv) > 1 else None
        path = optional_path if optional_path else ORCH_RM_WEIGHTS_PATH
        try:
            result = refresh_reward_weights(path=path)
            print(json.dumps(result))
            return True
        except Exception as e:
            print(json.dumps({"error": str(e)}))
            return False

    if len(argv) > 0 and argv[0] == "--shadow-tape":
        out_path = argv[1] if len(argv) > 1 else None
        try:
            weights = load_reward_weights()
            kalshi_trades = fetch_settled_trades_from_db(KALSHI_DB)
            poly_trades = fetch_settled_trades_from_db(POLY_DB)
            all_trades = kalshi_trades + poly_trades
            if not weights:
                weights = fit_reward_weights(all_trades)
            tape = build_counterfactual_tape(all_trades, weights)
            summary = {
                "n_trades": len(all_trades),
                "n_tape": len(tape),
                "n_z_w": sum(1 for r in tape if r["z_class"] == "z_w"),
                "n_z_l": sum(1 for r in tape if r["z_class"] == "z_l"),
                "n_neutral": sum(1 for r in tape if r["z_class"] == "neutral"),
                "total_reward": sum(r["reward_score"] for r in tape),
            }
            if out_path:
                import os as _os
                parent = _os.path.dirname(os.path.abspath(out_path))
                _os.makedirs(parent, exist_ok=True)
                with open(out_path, "a") as f:
                    for row in tape:
                        f.write(json.dumps(row) + chr(10))
                summary["written_path"] = out_path
                print(json.dumps(summary))
            else:
                print(json.dumps({"summary": summary, "tape": tape}))
            return True
        except Exception as e:
            print(json.dumps({"error": str(e)}))
            return False

    if len(argv) == 0:
        result = run_orch_rm_pipeline()
        print("\nPipeline result summary:")
        for k, v in result.items():
            print(f"  {k}: {v}")
        return True

    # Unknown args: show help
    print("Usage: orch_rm.py [--write-weights [PATH]] [--shadow-tape [PATH]]")
    return False


if __name__ == "__main__":
    import sys
    success = main(sys.argv[1:])
    sys.exit(0 if success else 1)
