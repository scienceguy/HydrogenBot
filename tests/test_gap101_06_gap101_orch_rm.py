#!/usr/bin/env python3
"""Unit tests for scripts/orch_rm.py (GAP101-06).

Covers PenaltyClassifier, ArtifactLogger, trade_to_plan, PairBuilder,
BTScorer, BoNSelector.
DRY only: pure/mocked fixtures, no live network/keys/services.
"""

import json
import math
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import orch_rm as orm


# ---------------------------------------------------------------------------
# PenaltyClassifier
# ---------------------------------------------------------------------------

class TestPenaltyClassifier:
    def setup_method(self):
        self.c = orm.PenaltyClassifier()

    def test_clean_plan_is_good(self):
        plan = {
            "test_failures": 0,
            "pytest_timeout_kill": False,
            "orders_2h": 5,
            "dollar_per_hour": 10.0,
            "n_trades": 30,
            "profit_factor": 1.5,
            "max_drawdown_dollars": 50.0,
            "anti_gaming": False,
            "net_ev_cents": 100.0,
        }
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is False
        assert score > 0  # net_ev_positive reward
        assert "anti_gaming" not in reasons
        assert "dd_150" not in reasons

    def test_test_failure_penalty(self):
        plan = {"test_failures": 2}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        assert score == 2 * orm.PENALTY_TEST_FAILURE
        assert "test_failure" in reasons

    def test_pytest_timeout_kill_penalty(self):
        plan = {"pytest_timeout_kill": True}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        assert score == orm.PENALTY_PYTEST_TIMEOUT_KILL
        assert "pytest_timeout_kill" in reasons

    def test_stalled_orders_penalty(self):
        plan = {"orders_2h": 0}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        assert score == orm.PENALTY_STALLED_ORDERS_2H
        assert "stalled_orders_2h" in reasons

    def test_orders_2h_neg_one_not_penalized(self):
        plan = {"orders_2h": -1}
        is_bad, _, _ = self.c.classify(plan)
        assert is_bad is False

    def test_stalled_pnl_penalty(self):
        plan = {"dollar_per_hour": -5.0}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        assert score == orm.PENALTY_STALLED_PNL_6H
        assert "stalled_pnl_6h" in reasons

    def test_pf_under_1_n20_penalty(self):
        plan = {"n_trades": 20, "profit_factor": 0.9}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        assert score == orm.PENALTY_PF_UNDER_1_00_N20
        assert "pf_under_1_00_n20" in reasons

    def test_pf_under_1_n19_not_penalized(self):
        plan = {"n_trades": 19, "profit_factor": 0.9}
        is_bad, _, _ = self.c.classify(plan)
        assert is_bad is False

    def test_dd_150_penalty(self):
        plan = {"max_drawdown_dollars": 150.0}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        assert score == orm.PENALTY_DD_150
        assert "dd_150" in reasons

    def test_dd_149_not_penalized(self):
        plan = {"max_drawdown_dollars": 149.0}
        is_bad, _, _ = self.c.classify(plan)
        assert is_bad is False

    def test_anti_gaming_penalty(self):
        plan = {"anti_gaming": True}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        assert score == orm.PENALTY_ANTI_GAMING
        assert "anti_gaming" in reasons

    def test_net_ev_positive_uncorroborated(self):
        plan = {"net_ev_cents": 100.0}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is False
        assert score == orm.REWARD_NET_EV_POSITIVE
        assert "net_ev_positive" in reasons
        assert "net_ev_positive_corroborated" not in reasons

    def test_net_ev_positive_corroborated(self):
        plan = {
            "net_ev_cents": 100.0,
            "realized_pnl": 50.0,
            "profit_factor": 1.2,
        }
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is False
        assert score == orm.REWARD_NET_EV_POSITIVE_CORROBORATED
        assert "net_ev_positive_corroborated" in reasons
        assert "net_ev_positive" not in reasons  # mutually exclusive

    def test_net_ev_positive_no_corroboration_without_both(self):
        plan = {"net_ev_cents": 100.0, "realized_pnl": 50.0}  # missing PF
        is_bad, score, reasons = self.c.classify(plan)
        assert score == orm.REWARD_NET_EV_POSITIVE
        assert "net_ev_positive" in reasons
        assert "net_ev_positive_corroborated" not in reasons

    def test_net_ev_negative_penalty(self):
        plan = {"net_ev_cents": -500.0}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        expected = orm.PENALTY_NET_EV_NEGATIVE * min(abs(-500.0) / 100.0, 5.0)
        assert score == pytest.approx(expected)
        assert "net_ev_negative" in reasons

    def test_net_ev_negative_capped_magnitude(self):
        plan = {"net_ev_cents": -1_000_000.0}  # magnitude capped at 5.0
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        expected = orm.PENALTY_NET_EV_NEGATIVE * 5.0
        assert score == pytest.approx(expected)

    def test_net_ev_zero_neutral(self):
        plan = {"net_ev_cents": 0.0}
        is_bad, score, _ = self.c.classify(plan)
        assert is_bad is False
        assert score == 0.0

    def test_ev_calibration_guard_penalty(self):
        plan = {"claimed_net_ev_cents": 100.0, "realized_pnl": -50.0}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        assert score == orm.PENALTY_EV_CALIBRATION_GUARD
        assert "ev_calibration_guard" in reasons

    def test_trade_net_positive(self):
        plan = {"net_pnl_cents": 300.0}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is False
        expected = orm.REWARD_TRADE_NET_POSITIVE * min(300.0 / 100.0, 5.0)
        assert score == pytest.approx(expected)
        assert "trade_net_positive" in reasons

    def test_trade_net_negative(self):
        plan = {"net_pnl_cents": -200.0}
        is_bad, score, reasons = self.c.classify(plan)
        assert is_bad is True
        expected = orm.PENALTY_TRADE_NET_NEGATIVE * min(abs(-200.0) / 100.0, 5.0)
        assert score == pytest.approx(expected)
        assert "trade_net_negative" in reasons

    def test_trade_net_zero_neutral(self):
        plan = {"net_pnl_cents": 0.0}
        is_bad, score, _ = self.c.classify(plan)
        assert is_bad is False
        assert score == 0.0

    def test_penalty_feature_returns_score(self):
        plan = {"test_failures": 1}
        assert self.c.penalty_feature(plan) == self.c.classify(plan)[1]


# ---------------------------------------------------------------------------
# trade_to_plan
# ---------------------------------------------------------------------------

class TestTradeToPlan:
    def test_trade_to_plan_positive_net_pnl(self):
        trade = {
            "trade_id": 1,
            "ticker": "KXBTC-26DEC",
            "side": "yes",
            "price_cents": 55,
            "contracts": 10,
            "fees_dollars": 0.0,
            "pnl_dollars": 10.0,
            "claimed_edge_cents": 5.0,
            "minutes_left": 120.0,
            "status": "settled",
        }
        plan = orm.trade_to_plan(trade)
        assert plan["plan_id"] == "trade_1"
        assert plan["net_pnl_cents"] == 1000.0
        assert plan["verdict"] == "APPROVE"
        assert plan["realized_pnl"] == 10.0
        assert plan["claimed_edge_cents"] == 5.0
        assert plan["claimed_net_ev_cents"] == 5.0

    def test_trade_to_plan_negative_net_pnl(self):
        trade = {
            "trade_id": 2,
            "ticker": "KXETH-26DEC",
            "side": "no",
            "price_cents": 40,
            "contracts": 5,
            "fees_dollars": 1.0,
            "pnl_dollars": -5.0,
            "claimed_edge_cents": None,
            "minutes_left": 30.0,
            "status": "settled",
        }
        plan = orm.trade_to_plan(trade)
        assert plan["net_pnl_cents"] == -500.0
        assert plan["verdict"] == "REJECT"
        assert plan["claimed_edge_cents"] == 0.0
        assert plan["claimed_net_ev_cents"] is None

    def test_trade_to_plan_zero_net_pnl(self):
        trade = {
            "trade_id": 3,
            "ticker": "KXSOL-26DEC",
            "side": "yes",
            "price_cents": 50,
            "contracts": 1,
            "fees_dollars": 0.0,
            "pnl_dollars": 0.0,
            "claimed_edge_cents": None,
            "minutes_left": 0.0,
            "status": "settled",
        }
        plan = orm.trade_to_plan(trade)
        assert plan["net_pnl_cents"] == 0.0
        assert plan["verdict"] == "NEUTRAL"


# ---------------------------------------------------------------------------
# PairBuilder
# ---------------------------------------------------------------------------

class TestPairBuilder:
    def setup_method(self):
        self.logger = MagicMock(spec=orm.ArtifactLogger)
        self.pb = orm.PairBuilder(self.logger)

    def _good_plan(self, pid="g1", agent="alpha", task="review_verdict", verdict="APPROVE"):
        return {
            "plan_id": pid,
            "from_agent": agent,
            "task_type": task,
            "target_hypothesis": "h",
            "verdict": verdict,
            "files_reviewed": ["tools/a.py"],
            "evidence_summary": "good +",
            "commit_sha": "abc",
            "artifact_sources": ["ev1"],
            "slot_assignments": {"alpha": "alpha"},
        }

    def _bad_plan(self, pid="b1", agent="beta", task="review_verdict", verdict="REJECT"):
        return {
            "plan_id": pid,
            "from_agent": agent,
            "task_type": task,
            "target_hypothesis": "h",
            "verdict": verdict,
            "files_reviewed": [],
            "evidence_summary": "bad",
            "commit_sha": "def",
            "artifact_sources": [],
            "slot_assignments": {},
        }

    def test_collect_plans_from_verdicts_approve_with_plus_goes_good(self):
        verdicts = [
            {
                "id": "v1",
                "from_agent": "alpha",
                "hypothesis": "h1",
                "verdict": "APPROVE",
                "reviewer": "alpha",
                "files_reviewed": ["a.py"],
                "evidence_summary": "positive + result",
                "commit_sha": "sha1",
            }
        ]
        self.pb.collect_plans_from_verdicts(verdicts)
        assert len(self.pb.good_plans) == 1
        assert len(self.pb.bad_plans) == 0

    def test_collect_plans_from_verdicts_reject_goes_bad(self):
        verdicts = [
            {
                "id": "v1",
                "from_agent": "alpha",
                "hypothesis": "h1",
                "verdict": "REJECT",
                "reviewer": "alpha",
                "files_reviewed": [],
                "evidence_summary": "",
                "commit_sha": "",
            }
        ]
        self.pb.collect_plans_from_verdicts(verdicts)
        assert len(self.pb.bad_plans) == 1
        assert len(self.pb.good_plans) == 0

    def test_collect_plans_from_cohort_c_pf_over_1_goes_good(self):
        stats = {
            "mode_a": {
                "profit_factor": 1.5,
                "$/hr": 10.0,
                "n_trades": 25,
            }
        }
        self.pb.collect_plans_from_cohort_c(stats)
        assert len(self.pb.good_plans) == 1
        assert len(self.pb.bad_plans) == 0

    def test_collect_plans_from_cohort_c_pf_under_1_goes_bad(self):
        stats = {
            "mode_a": {
                "profit_factor": 0.8,
                "$/hr": -5.0,
                "n_trades": 10,
            }
        }
        self.pb.collect_plans_from_cohort_c(stats)
        assert len(self.pb.bad_plans) == 1
        assert len(self.pb.good_plans) == 0

    def test_collect_plans_from_trades_positive_good_negative_bad(self):
        trades = [
            {"trade_id": 1, "ticker": "A", "side": "yes", "price_cents": 50,
             "contracts": 1, "fees_dollars": 0.0, "pnl_dollars": 5.0,
             "claimed_edge_cents": 3.0, "minutes_left": 60.0},
            {"trade_id": 2, "ticker": "B", "side": "no", "price_cents": 40,
             "contracts": 1, "fees_dollars": 1.0, "pnl_dollars": -3.0,
             "claimed_edge_cents": 2.0, "minutes_left": 30.0},
        ]
        self.pb.collect_plans_from_trades(trades)
        assert len(self.pb.good_plans) == 1
        assert len(self.pb.bad_plans) == 1

    def test_collect_plans_from_trades_skips_null_edge(self):
        trades = [
            {"trade_id": 1, "ticker": "A", "side": "yes", "price_cents": 50,
             "contracts": 1, "fees_dollars": 0.0, "pnl_dollars": 5.0,
             "claimed_edge_cents": None, "minutes_left": 60.0},
        ]
        self.pb.collect_plans_from_trades(trades)
        assert len(self.pb.good_plans) == 0
        assert len(self.pb.bad_plans) == 0

    def test_build_pairs_no_good_returns_empty(self):
        self.pb.bad_plans = [self._bad_plan()]
        pairs = self.pb.build_pairs()
        assert pairs == []

    def test_build_pairs_no_bad_self_pairs(self):
        self.pb.good_plans = [self._good_plan()]
        pairs = self.pb.build_pairs()
        assert len(pairs) == 1
        assert pairs[0][0] is pairs[0][1]  # self-pair

    def test_build_pairs_one_each_returns_one_pair(self):
        self.pb.good_plans = [self._good_plan("g1")]
        self.pb.bad_plans = [self._bad_plan("b1")]
        pairs = self.pb.build_pairs(ratio=1.0)  # ratio=1.0 -> k_bad=1
        assert len(pairs) == 1
        assert pairs[0][0]["plan_id"] == "g1"
        assert pairs[0][1]["plan_id"] == "b1"

    def test_build_pairs_three_to_one_ratio(self):
        self.pb.good_plans = [self._good_plan(f"g{i}") for i in range(2)]
        self.pb.bad_plans = [self._bad_plan(f"b{i}") for i in range(6)]
        pairs = self.pb.build_pairs(ratio=0.25)
        assert len(pairs) == 2 * 3  # 2 good * 3 bad each


# ---------------------------------------------------------------------------
# BTScorer
# ---------------------------------------------------------------------------

class TestBTScorer:
    def test_scorer_empty_plans(self):
        s = orm.BTScorer([], [])
        assert s.feature_weights == {}

    def test_feature_vector_basic(self):
        good = [{"plan_id": "g1", "from_agent": "alpha", "task_type": "review_verdict",
                 "files_reviewed": ["a.py"], "artifact_sources": ["ev1"],
                 "slot_assignments": {}, "anti_gaming": False,
                 "net_ev_cents": 0.0}]
        bad = [{"plan_id": "b1", "from_agent": "beta", "task_type": "review_verdict",
                "files_reviewed": [], "artifact_sources": [],
                "slot_assignments": {}, "anti_gaming": False,
                "net_ev_cents": 0.0}]
        s = orm.BTScorer(good, bad)
        plan = {
            "files_reviewed": ["a.py", "b.py"],
            "artifact_sources": ["ev1", "ev2"],
            "from_agent": "alpha",
            "slot_assignments": {"alpha": "alpha"},
            "task_type": "review_verdict",
            "anti_gaming": False,
            "net_ev_cents": 0.0,
        }
        fv = s._feature_vector(plan)
        assert fv["scope_specificity"] == 2.0
        assert fv["evidence_grounding"] == 2.0
        assert fv["anti_gaming_penalty"] == 0.0
        assert fv["net_ev_cents"] == 0.0

    def test_feature_vector_anti_gaming_penalty(self):
        good = [{"plan_id": "g1", "from_agent": "alpha", "task_type": "review_verdict",
                 "files_reviewed": [], "artifact_sources": [],
                 "slot_assignments": {}, "anti_gaming": False,
                 "net_ev_cents": 0.0}]
        bad = [{"plan_id": "b1", "from_agent": "beta", "task_type": "review_verdict",
                "files_reviewed": [], "artifact_sources": [],
                "slot_assignments": {}, "anti_gaming": False,
                "net_ev_cents": 0.0}]
        s = orm.BTScorer(good, bad)
        plan = {"anti_gaming": True, "net_ev_cents": 0.0,
                "files_reviewed": [], "artifact_sources": [],
                "from_agent": "gamma", "slot_assignments": {}, "task_type": "default"}
        fv = s._feature_vector(plan)
        assert fv["anti_gaming_penalty"] == -10.0

    def test_score_plan_returns_float(self):
        s = orm.BTScorer([], [])
        score = s.score_plan({})
        assert isinstance(score, float)

    def test_preference_probability_range(self):
        s = orm.BTScorer([], [])
        p_low = s.preference_probability(0.0, 10.0)
        p_high = s.preference_probability(10.0, 0.0)
        assert 0.0 < p_low < 0.5
        assert 0.5 < p_high < 1.0
        assert s.preference_probability(5.0, 5.0) == 0.5

    def test_preference_probability_clipping(self):
        s = orm.BTScorer([], [])
        p = s.preference_probability(100.0, -100.0)
        assert p > 0.999


# ---------------------------------------------------------------------------
# BoNSelector
# ---------------------------------------------------------------------------

class TestBoNSelector:
    def test_select_best_of_n_empty_raises(self):
        s = orm.BTScorer([], [])
        sel = orm.BoNSelector(s, n_candidates=3)
        with pytest.raises(ValueError, match="No candidates"):
            sel.select_best_of_n([])

    def test_select_best_of_n_single(self):
        s = orm.BTScorer([], [])
        sel = orm.BoNSelector(s, n_candidates=3)
        plan = {"plan_id": "p1", "task_type": "review_verdict", "slot_assignments": {},
                "files_reviewed": [], "artifact_sources": [],
                "target_hypothesis": "h", "verdict": "UNKNOWN"}
        result, score = sel.select_best_of_n([plan])
        assert result is plan
        assert isinstance(score, float)

    def test_select_best_of_n_picks_highest_score(self):
        s = orm.BTScorer([], [])
        sel = orm.BoNSelector(s, n_candidates=3)
        plans = [
            {"plan_id": "p1", "task_type": "review_verdict", "slot_assignments": {},
             "files_reviewed": [], "artifact_sources": [],
             "target_hypothesis": "h1", "verdict": "UNKNOWN"},
            {"plan_id": "p2", "task_type": "cohort_c_analysis", "slot_assignments": {},
             "files_reviewed": [], "artifact_sources": [],
             "target_hypothesis": "h2", "verdict": "UNKNOWN"},
        ]
        result, score = sel.select_best_of_n(plans)
        assert result in plans
        assert isinstance(score, float)

    def test_weighted_bon_voting_empty_raises(self):
        s = orm.BTScorer([], [])
        sel = orm.BoNSelector(s, n_candidates=3)
        with pytest.raises(ValueError, match="No candidates"):
            sel.weighted_bon_voting([])

    def test_weighted_bon_voting_single(self):
        s = orm.BTScorer([], [])
        sel = orm.BoNSelector(s, n_candidates=3)
        plan = {"plan_id": "p1", "task_type": "review_verdict", "slot_assignments": {},
                "files_reviewed": [], "artifact_sources": [],
                "target_hypothesis": "h", "verdict": "UNKNOWN"}
        result, score = sel.weighted_bon_voting([plan])
        assert result is plan
        assert "_wbon_weight" not in plan  # weight cleaned up

    def test_generate_candidate_plans(self):
        good = [{"plan_id": "g1", "from_agent": "alpha", "task_type": "review_verdict",
                 "files_reviewed": [], "artifact_sources": [], "slot_assignments": {}}]
        bad = [{"plan_id": "b1", "from_agent": "beta", "task_type": "review_verdict",
                "files_reviewed": [], "artifact_sources": [], "slot_assignments": {}}]
        s = orm.BTScorer(good, bad)
        sel = orm.BoNSelector(s, n_candidates=3)
        candidates = sel.generate_candidate_plans("Lambda", {"seed": 42})
        assert len(candidates) == 3
        for c in candidates:
            assert c["slot_assignments"]["Lambda"] in ("alpha", "beta", "gamma",
                                                       "delta", "epsilon", "zeta")
            assert "plan_id" in c

    def test_weight_applies_evidence_grounding(self):
        s = orm.BTScorer([], [])
        sel = orm.BoNSelector(s, n_candidates=2)
        plans = [
            {"plan_id": "p1", "task_type": "review_verdict", "slot_assignments": {},
             "files_reviewed": [], "artifact_sources": ["a", "b"],
             "target_hypothesis": "h1", "verdict": "UNKNOWN"},
            {"plan_id": "p2", "task_type": "review_verdict", "slot_assignments": {},
             "files_reviewed": [], "artifact_sources": [],
             "target_hypothesis": "h2", "verdict": "UNKNOWN"},
        ]
        result, score = sel.weighted_bon_voting(plans)
        assert "_wbon_weight" not in plans[0]
        assert "_wbon_weight" not in plans[1]
        assert result in plans


# ---------------------------------------------------------------------------
# ArtifactLogger - mocked DB paths
# ---------------------------------------------------------------------------

class TestArtifactLogger:
    def test_init_connects_dbs(self, monkeypatch, tmp_path):
        mp_db = tmp_path / "mempalace.sqlite3"
        kl_db = tmp_path / "kalshi.sqlite3"
        monkeypatch.setattr(orm, "MEMPALACE_DB", str(mp_db))
        monkeypatch.setattr(orm, "KALSHI_DB", str(kl_db))
        # Create tables so connections succeed
        conn = sqlite3.connect(str(mp_db))
        conn.execute("CREATE TABLE events (id INTEGER, type TEXT, from_agent TEXT, "
                     "to_agent TEXT, status TEXT, body TEXT, created_at TEXT)")
        conn.execute("CREATE TABLE event_artifacts (event_id INTEGER, artifact_id TEXT)")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(str(kl_db))
        conn.execute("CREATE TABLE signals (mode TEXT, outcome_pnl REAL, edge REAL, "
                     "price_cents REAL, ts TEXT)")
        conn.execute("CREATE TABLE orders (id INTEGER, ticker TEXT, side TEXT, "
                     "price_cents INTEGER, contracts INTEGER, fees_dollars REAL, "
                     "pnl_dollars REAL, edge REAL, minutes_left REAL, ts TEXT, "
                     "status TEXT)")
        conn.commit()
        conn.close()

        logger = orm.ArtifactLogger()
        assert logger.mempalace_conn is not None
        assert logger.kalshi_conn is not None
        logger.close()

    def test_fetch_review_verdicts_empty(self, monkeypatch, tmp_path):
        mp_db = tmp_path / "mempalace.sqlite3"
        kl_db = tmp_path / "kalshi.sqlite3"
        monkeypatch.setattr(orm, "MEMPALACE_DB", str(mp_db))
        monkeypatch.setattr(orm, "KALSHI_DB", str(kl_db))
        conn = sqlite3.connect(str(mp_db))
        conn.execute("CREATE TABLE events (id INTEGER, type TEXT, from_agent TEXT, "
                     "to_agent TEXT, status TEXT, body TEXT, created_at TEXT)")
        conn.execute("CREATE TABLE event_artifacts (event_id INTEGER, artifact_id TEXT)")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(str(kl_db))
        conn.execute("CREATE TABLE signals (mode TEXT, outcome_pnl REAL, edge REAL, "
                     "price_cents REAL, ts TEXT)")
        conn.execute("CREATE TABLE orders (id INTEGER, ticker TEXT, side TEXT, "
                     "price_cents INTEGER, contracts INTEGER, fees_dollars REAL, "
                     "pnl_dollars REAL, edge REAL, minutes_left REAL, ts TEXT, "
                     "status TEXT)")
        conn.commit()
        conn.close()

        logger = orm.ArtifactLogger()
        assert logger.fetch_review_verdicts() == []
        logger.close()

    def test_fetch_settled_trades_missing_table_returns_empty(self, monkeypatch, tmp_path):
        mp_db = tmp_path / "mempalace.sqlite3"
        kl_db = tmp_path / "kalshi.sqlite3"
        monkeypatch.setattr(orm, "MEMPALACE_DB", str(mp_db))
        monkeypatch.setattr(orm, "KALSHI_DB", str(kl_db))
        conn = sqlite3.connect(str(mp_db))
        conn.execute("CREATE TABLE events (id INTEGER, type TEXT, from_agent TEXT, "
                     "to_agent TEXT, status TEXT, body TEXT, created_at TEXT)")
        conn.execute("CREATE TABLE event_artifacts (event_id INTEGER, artifact_id TEXT)")
        conn.commit()
        conn.close()
        conn = sqlite3.connect(str(kl_db))
        conn.execute("CREATE TABLE signals (mode TEXT, outcome_pnl REAL, edge REAL, "
                     "price_cents REAL, ts TEXT)")
        # No 'orders' table -> should return []
        conn.commit()
        conn.close()

        logger = orm.ArtifactLogger()
        assert logger.fetch_settled_trades() == []
        logger.close()
