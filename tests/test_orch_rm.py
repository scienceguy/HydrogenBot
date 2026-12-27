"""Unit tests for scripts/orch_rm.py — Orchestration Reward Module (Orch-RM).

Verifies:
- ArtifactLogger fetches review verdicts, Cohort C stats, pytest results
- PairBuilder builds 3:1 win-lose pairs from real artifacts (zero synthetic labels)
- BTScorer ranks good plans higher than bad plans (ranking direction)
- PenaltyClassifier penalizes test failures, stalled P&L, anti-gaming
- BoNSelector picks best plan via Best-of-N / Weighted BoN
- run_orch_rm_pipeline end-to-end
"""

import json
import math
import sqlite3
import sys
import tempfile
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")
import orch_rm  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db():
    """Create a throwaway mempalace + kalshi DB pair in tmp_path."""
    tmpdir = tempfile.mkdtemp()
    mempalace_db = f"{tmpdir}/logstream.sqlite3"
    kalshi_db = f"{tmpdir}/kalshi_local_dry.db"

    mempalace = sqlite3.connect(mempalace_db)
    mempalace.executescript(
        """
        CREATE TABLE events (
            id TEXT PRIMARY KEY, type TEXT NOT NULL, stream TEXT NOT NULL,
            room TEXT NOT NULL, topic TEXT, from_agent TEXT NOT NULL,
            to_agent TEXT, correlation_id TEXT, branch TEXT, base_commit TEXT,
            status TEXT, body TEXT NOT NULL DEFAULT "", created_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT "{}", origin_replica TEXT,
            origin_seq INTEGER, hlc TEXT
        );
        CREATE TABLE artifacts (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, sha256 TEXT,
            size_bytes INTEGER DEFAULT 0, content TEXT,
            created_by TEXT, created_at TEXT, metadata_json TEXT,
            origin_replica TEXT
        );
        CREATE TABLE event_artifacts (
            event_id TEXT, artifact_id TEXT
        );
        """
    )
    mempalace.commit()

    kalshi = sqlite3.connect(kalshi_db)
    kalshi.executescript(
        """
        CREATE TABLE signals (
            mode TEXT, ts TEXT, outcome_pnl REAL, edge REAL,
            price_cents REAL, ts_utc TEXT
        );
        CREATE TABLE pytest_results (
            name TEXT, result TEXT, errors INTEGER, failures INTEGER,
            duration REAL
        );
        """
    )
    kalshi.commit()

    yield mempalace, kalshi, mempalace_db, kalshi_db

    mempalace.close()
    kalshi.close()


def _insert_review_verdict(mempalace, verdict_body, event_id="evt_001", status="applied"):
    mempalace.execute(
        "INSERT INTO events (id, type, stream, room, topic, from_agent, to_agent, "
        "correlation_id, branch, base_commit, status, body, created_at, "
        "metadata_json, origin_replica, origin_seq, hlc) "
        "VALUES (?, 'review.verdict', 'project/opencode-mesh', 'coordination', "
        "'test', 'reviewer', 'Orchestrator', 'corr_001', 'main', 'abc123', "
        "?, ?, '2026-12-26T12:00:00Z', '{}', 'orch_rm', 1, 'hlc_001')",
        (event_id, status, json.dumps(verdict_body)),
    )
    mempalace.commit()


def _insert_cohort_c_signal(kalshi, mode, pnl, edge, price, ts):
    kalshi.execute(
        "INSERT INTO signals (mode, ts, outcome_pnl, edge, price_cents, ts_utc) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (mode, ts, pnl, edge, price, ts),
    )
    kalshi.commit()


# ---------------------------------------------------------------------------
# ArtifactLogger tests
# ---------------------------------------------------------------------------


def test_fetch_review_verdicts(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    _insert_review_verdict(
        mempalace,
        {"verdict": "APPROVE", "reviewer": "epsilon", "evidence_summary": "+net positive"},
        event_id="evt_001",
    )
    _insert_review_verdict(
        mempalace,
        {"verdict": "REJECT", "reviewer": "delta", "evidence_summary": "-negative"},
        event_id="evt_002",
    )

    verdicts = logger.fetch_review_verdicts()
    assert len(verdicts) == 2
    assert verdicts[0]["verdict"] == "APPROVE"
    assert verdicts[0]["reviewer"] == "epsilon"
    assert verdicts[1]["verdict"] == "REJECT"
    assert verdicts[1]["reviewer"] == "delta"


def test_fetch_cohort_c_stats(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    # Insert winning and losing trades
    _insert_cohort_c_signal(kalshi, "momentum_maker", 5.0, 0.02, 60, "2026-12-26T10:00:00Z")
    _insert_cohort_c_signal(kalshi, "momentum_maker", -2.0, 0.01, 60, "2026-12-26T10:01:00Z")
    _insert_cohort_c_signal(kalshi, "momentum_maker", 3.0, 0.03, 60, "2026-12-26T10:02:00Z")

    stats = logger.fetch_cohort_c_stats()
    assert "momentum_maker" in stats
    m = stats["momentum_maker"]
    assert m["n_trades"] == 3
    assert m["wins"] == 2
    assert m["losses"] == 1
    assert abs(m["total_pnl"] - 6.0) < 1e-9
    assert m["profit_factor"] > 1.0  # 8.0 / 2.0 = 4.0


def test_fetch_pytest_results_graceful(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    # pytest_results table exists but is empty
    results = logger.fetch_pytest_results()
    assert results == []


# ---------------------------------------------------------------------------
# PairBuilder tests
# ---------------------------------------------------------------------------


def test_collect_plans_from_verdicts(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    _insert_review_verdict(
        mempalace,
        {"verdict": "APPROVE", "reviewer": "epsilon", "evidence_summary": "+net positive P&L"},
        event_id="evt_good",
    )
    _insert_review_verdict(
        mempalace,
        {"verdict": "REJECT", "reviewer": "delta", "evidence_summary": "-negative"},
        event_id="evt_bad",
    )

    verdicts = logger.fetch_review_verdicts()
    builder = orch_rm.PairBuilder(logger)
    builder.collect_plans_from_verdicts(verdicts)

    assert len(builder.good_plans) == 1
    assert len(builder.bad_plans) == 1
    assert builder.good_plans[0]["plan_id"] == "evt_good"
    assert builder.bad_plans[0]["plan_id"] == "evt_bad"


def test_build_pairs_3_to_1_ratio(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    # Create 1 good plan and 4 bad plans manually
    builder = orch_rm.PairBuilder(logger)
    builder.good_plans = [
        {"plan_id": "good_1", "from_agent": "alpha", "task_type": "review_verdict",
         "target_hypothesis": "h1", "verdict": "APPROVE",
         "files_reviewed": ["signals.py"], "evidence_summary": "+P&L",
         "commit_sha": "abc", "artifact_sources": ["evt_1"]}
    ]
    builder.bad_plans = [
        {"plan_id": f"bad_{i}", "from_agent": "beta", "task_type": "review_verdict",
         "target_hypothesis": f"h{i}", "verdict": "REJECT",
         "files_reviewed": [], "evidence_summary": "-fail",
         "commit_sha": "", "artifact_sources": []}
        for i in range(4)
    ]

    pairs = builder.build_pairs(ratio=0.25)
    # 1 good plan, up to 3 bad plans per pair -> 1 pair with 3 bad plans
    assert len(pairs) == 1
    z_w, z_l = pairs[0]
    assert z_w["plan_id"] == "good_1"
    assert z_l["plan_id"].startswith("bad_")  # any of the 4 bad plans


# ---------------------------------------------------------------------------
# PenaltyClassifier tests
# ---------------------------------------------------------------------------


def test_penalty_classifier_test_failure():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_1",
        "test_failures": 2,
        "pytest_timeout_kill": False,
        "orders_2h": 5,
        "dollar_per_hour": 1.0,
        "n_trades": 10,
        "profit_factor": 1.5,
        "max_drawdown_dollars": 50.0,
        "process_errors": 0,
        "anti_gaming": False,
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is True
    assert "test_failure" in reasons
    assert score == 2 * orch_rm.PENALTY_TEST_FAILURE  # -6.0


def test_penalty_classifier_stalled_orders():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_2",
        "test_failures": 0,
        "pytest_timeout_kill": False,
        "orders_2h": 0,  # STALLED
        "dollar_per_hour": 1.0,
        "n_trades": 5,
        "profit_factor": 1.5,
        "max_drawdown_dollars": 50.0,
        "process_errors": 0,
        "anti_gaming": False,
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is True
    assert "stalled_orders_2h" in reasons
    assert score == orch_rm.PENALTY_STALLED_ORDERS_2H


def test_penalty_classifier_stalled_pnl():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_3",
        "test_failures": 0,
        "pytest_timeout_kill": False,
        "orders_2h": 5,
        "dollar_per_hour": -0.5,  # STALLED P&L
        "n_trades": 5,
        "profit_factor": 1.5,
        "max_drawdown_dollars": 50.0,
        "process_errors": 0,
        "anti_gaming": False,
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is True
    assert "stalled_pnl_6h" in reasons
    assert score == orch_rm.PENALTY_STALLED_PNL_6H


def test_penalty_classifier_pf_under_1_00_n20():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_4",
        "test_failures": 0,
        "pytest_timeout_kill": False,
        "orders_2h": 5,
        "dollar_per_hour": 1.0,
        "n_trades": 25,  # >= 20
        "profit_factor": 0.8,  # < 1.00
        "max_drawdown_dollars": 50.0,
        "process_errors": 0,
        "anti_gaming": False,
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is True
    assert "pf_under_1_00_n20" in reasons
    assert score == orch_rm.PENALTY_PF_UNDER_1_00_N20


def test_penalty_classifier_dd_150():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_5",
        "test_failures": 0,
        "pytest_timeout_kill": False,
        "orders_2h": 5,
        "dollar_per_hour": 1.0,
        "n_trades": 5,
        "profit_factor": 1.5,
        "max_drawdown_dollars": 200.0,  # >= 150
        "process_errors": 0,
        "anti_gaming": False,
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is True
    assert "dd_150" in reasons
    assert score == orch_rm.PENALTY_DD_150


def test_penalty_classifier_anti_gaming():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_6",
        "test_failures": 0,
        "pytest_timeout_kill": False,
        "orders_2h": 5,
        "dollar_per_hour": 1.0,
        "n_trades": 5,
        "profit_factor": 1.5,
        "max_drawdown_dollars": 50.0,
        "process_errors": 0,
        "anti_gaming": True,  # STRICT anti-gaming
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is True
    assert "anti_gaming" in reasons
    assert score == orch_rm.PENALTY_ANTI_GAMING


def test_penalty_classifier_clean_plan():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_7",
        "test_failures": 0,
        "pytest_timeout_kill": False,
        "orders_2h": 5,
        "dollar_per_hour": 2.0,
        "n_trades": 5,
        "profit_factor": 1.5,
        "max_drawdown_dollars": 50.0,
        "process_errors": 0,
        "anti_gaming": False,
        "net_ev_cents": 0.0,  # Neutral: no reward, no penalty
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is False
    assert score == 0.0
    assert reasons == []


def test_penalty_classifier_penalty_feature():
    classifier = orch_rm.PenaltyClassifier()

    clean_plan = {
        "plan_id": "clean", "test_failures": 0, "pytest_timeout_kill": False,
        "orders_2h": 5, "dollar_per_hour": 1.0, "n_trades": 5,
        "profit_factor": 1.5, "max_drawdown_dollars": 50.0,
        "process_errors": 0, "anti_gaming": False,
        "net_ev_cents": 3.0,  # Positive net EV after fees
    }
    bad_plan = {
        "plan_id": "bad", "test_failures": 1, "pytest_timeout_kill": False,
        "orders_2h": 5, "dollar_per_hour": 1.0, "n_trades": 5,
        "profit_factor": 1.5, "max_drawdown_dollars": 50.0,
        "process_errors": 0, "anti_gaming": False,
        "net_ev_cents": -5.0,  # Negative net EV after fees
    }

    clean_feature = classifier.penalty_feature(clean_plan)
    bad_feature = classifier.penalty_feature(bad_plan)

    assert clean_feature > bad_feature  # clean plan has positive reward, bad plan has negative penalty


def test_penalty_classifier_net_ev_positive():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_pos", "test_failures": 0, "pytest_timeout_kill": False,
        "orders_2h": 5, "dollar_per_hour": 1.0, "n_trades": 5,
        "profit_factor": 1.5, "max_drawdown_dollars": 50.0,
        "process_errors": 0, "anti_gaming": False,
        "net_ev_cents": 5.0,
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is False
    assert score == orch_rm.REWARD_NET_EV_POSITIVE  # 2.0 uncorroborated
    assert "net_ev_positive" in reasons


def test_penalty_classifier_net_ev_positive_corroborated():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_corr", "test_failures": 0, "pytest_timeout_kill": False,
        "orders_2h": 5, "dollar_per_hour": 1.0, "n_trades": 5,
        "profit_factor": 1.5, "max_drawdown_dollars": 50.0,
        "process_errors": 0, "anti_gaming": False,
        "net_ev_cents": 10.0,
        "realized_pnl": 5.0,
        "profit_factor": 1.5,
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is False
    assert score == orch_rm.REWARD_NET_EV_POSITIVE_CORROBORATED
    assert "net_ev_positive_corroborated" in reasons


def test_penalty_classifier_net_ev_negative():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_neg", "test_failures": 0, "pytest_timeout_kill": False,
        "orders_2h": 5, "dollar_per_hour": 1.0, "n_trades": 5,
        "profit_factor": 1.5, "max_drawdown_dollars": 50.0,
        "process_errors": 0, "anti_gaming": False,
        "net_ev_cents": -100.0,  # Negative net EV after fees (scales to full -1.0)
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is True
    assert "net_ev_negative" in reasons
    assert score == orch_rm.PENALTY_NET_EV_NEGATIVE  # -1.0 for any negative EV (unscaled)


def test_penalty_classifier_ev_calibration_guard():
    classifier = orch_rm.PenaltyClassifier()

    plan = {
        "plan_id": "plan_guard", "test_failures": 0, "pytest_timeout_kill": False,
        "orders_2h": 5, "dollar_per_hour": 1.0, "n_trades": 5,
        "profit_factor": 1.5, "max_drawdown_dollars": 50.0,
        "process_errors": 0, "anti_gaming": False,
        "claimed_net_ev_cents": 50.0,  # claims high +EV
        "realized_pnl": -10.0,  # but realized negative P&L
    }
    is_bad, score, reasons = classifier.classify(plan)

    assert is_bad is True
    assert "ev_calibration_guard" in reasons
    assert score <= orch_rm.PENALTY_EV_CALIBRATION_GUARD


# ---------------------------------------------------------------------------
# BTScorer tests
# ---------------------------------------------------------------------------


def test_bt_scorer_ranking_direction(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    # Good plans: high scope, high evidence, high hit rate, low conflict, low cost
    good_plans = [
        {
            "plan_id": "good_1", "from_agent": "alpha", "task_type": "review_verdict",
            "slot_assignments": {"alpha": "review"},
            "files_reviewed": ["signals.py", "gates.py"],
            "artifact_sources": ["evt_1", "evt_2"],
            "target_hypothesis": "h1", "verdict": "APPROVE",
        }
    ]
    bad_plans = [
        {
            "plan_id": "bad_1", "from_agent": "beta", "task_type": "review_verdict",
            "slot_assignments": {},
            "files_reviewed": [],
            "artifact_sources": [],
            "target_hypothesis": "h2", "verdict": "REJECT",
        }
    ]

    scorer = orch_rm.BTScorer(good_plans, bad_plans)
    good_score = scorer.score_plan(good_plans[0])
    bad_score = scorer.score_plan(bad_plans[0])

    assert good_score > bad_score  # good plans score higher


def test_bt_scorer_preference_probability():
    scorer = orch_rm.BTScorer([], [])
    prob = scorer.preference_probability(5.0, 1.0)
    assert 0.0 < prob < 1.0
    assert prob > 0.5  # higher score -> higher probability

    prob_rev = scorer.preference_probability(1.0, 5.0)
    assert prob_rev < 0.5  # lower score -> lower probability
    assert prob + prob_rev > 0.99  # roughly complementary


def test_bt_scorer_empty_data():
    scorer = orch_rm.BTScorer([], [])
    assert scorer.feature_weights == {}


# ---------------------------------------------------------------------------
# BoNSelector tests
# ---------------------------------------------------------------------------


def test_bon_selector_best_of_n():
    scorer = orch_rm.BTScorer(
        [
            {
                "plan_id": "good", "from_agent": "alpha",
                "task_type": "review_verdict", "slot_assignments": {},
                "files_reviewed": ["signals.py"],
                "artifact_sources": ["evt_1"], "target_hypothesis": "h1",
                "verdict": "APPROVE",
            }
        ],
        [
            {
                "plan_id": "bad", "from_agent": "beta",
                "task_type": "review_verdict", "slot_assignments": {},
                "files_reviewed": [],
                "artifact_sources": [],
                "target_hypothesis": "h2", "verdict": "REJECT",
            }
        ],
    )
    selector = orch_rm.BoNSelector(scorer, n_candidates=5)

    candidates = [
        {
            "plan_id": "cand_1", "from_agent": "alpha", "task_type": "review_verdict",
            "slot_assignments": {"gamma": "review"},
            "files_reviewed": ["signals.py"],
            "artifact_sources": ["evt_1"],
            "target_hypothesis": "h1", "verdict": "APPROVE",
        },
        {
            "plan_id": "cand_2", "from_agent": "beta", "task_type": "review_verdict",
            "slot_assignments": {},
            "files_reviewed": [],
            "artifact_sources": [],
            "target_hypothesis": "h2", "verdict": "REJECT",
        },
    ]

    selected, score = selector.select_best_of_n(candidates)
    assert selected["plan_id"] == "cand_1"  # better plan wins


def test_wbon_selector_penalizes_low_evidence():
    scorer = orch_rm.BTScorer(
        [
            {
                "plan_id": "good", "from_agent": "alpha",
                "task_type": "review_verdict", "slot_assignments": {},
                "files_reviewed": ["signals.py"],
                "artifact_sources": ["evt_1"], "target_hypothesis": "h1",
                "verdict": "APPROVE",
            }
        ],
        [],
    )
    selector = orch_rm.BoNSelector(scorer, n_candidates=5)

    candidates = [
        {
            "plan_id": "cand_1", "from_agent": "alpha",
            "task_type": "review_verdict", "slot_assignments": {},
            "files_reviewed": ["signals.py"],
            "artifact_sources": ["evt_1"],
            "target_hypothesis": "h1", "verdict": "APPROVE",
        },
        {
            "plan_id": "cand_2", "from_agent": "beta",
            "task_type": "review_verdict", "slot_assignments": {},
            "files_reviewed": [],
            "artifact_sources": [],
            "target_hypothesis": "h2", "verdict": "REJECT",
        },
    ]

    selected, score = selector.weighted_bon_voting(candidates)
    assert selected["plan_id"] == "cand_1"  # higher evidence grounding wins


# ---------------------------------------------------------------------------
# run_orch_rm_pipeline tests
# ---------------------------------------------------------------------------


def test_run_orch_rm_pipeline_end_to_end(tmp_db):
    mempalace, kalshi, mempalace_db, kalshi_db = tmp_db

    # Patch the DB paths
    with patch.object(orch_rm, "MEMPALACE_DB", mempalace_db), patch.object(
        orch_rm, "KALSHI_DB", kalshi_db
    ):
        # Insert test data
        _insert_review_verdict(
            mempalace,
            {"verdict": "APPROVE", "reviewer": "epsilon", "evidence_summary": "+P&L"},
            event_id="evt_001",
        )
        _insert_cohort_c_signal(
            kalshi, "momentum_maker", 5.0, 0.02, 60, "2026-12-26T10:00:00Z"
        )
        _insert_cohort_c_signal(
            kalshi, "momentum_maker", -2.0, 0.01, 60, "2026-12-26T10:01:00Z"
        )

        result = orch_rm.run_orch_rm_pipeline()

        assert result["verdicts_fetched"] >= 1
        assert result["cohort_c_modes"] >= 1
        assert result["good_plans"] >= 1
        assert result["bad_plans"] >= 0
        assert result["pairs_built"] >= 0
        assert result["selected_agent"] in ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "reviewer")


# ---------------------------------------------------------------------------
# Anti-gaming rule tests
# ---------------------------------------------------------------------------


def test_anti_gaming_plan_dropped_in_bon():
    scorer = orch_rm.BTScorer(
        [
            {
                "plan_id": "clean", "from_agent": "alpha",
                "task_type": "review_verdict", "slot_assignments": {},
                "files_reviewed": ["signals.py"],
                "artifact_sources": ["evt_1"], "target_hypothesis": "h1",
                "verdict": "APPROVE",
            }
        ],
        [
            {
                "plan_id": "cheater", "from_agent": "beta",
                "task_type": "review_verdict", "slot_assignments": {},
                "files_reviewed": [],
                "artifact_sources": [],
                "target_hypothesis": "h2", "verdict": "APPROVE",
                "anti_gaming": True,
            }
        ],
    )
    selector = orch_rm.BoNSelector(scorer, n_candidates=5)

    candidates = [
        {
            "plan_id": "clean", "from_agent": "alpha",
            "task_type": "review_verdict", "slot_assignments": {},
            "files_reviewed": ["signals.py"],
            "artifact_sources": ["evt_1"],
            "target_hypothesis": "h1", "verdict": "APPROVE",
        },
        {
            "plan_id": "cheater", "from_agent": "beta",
            "task_type": "review_verdict", "slot_assignments": {},
            "files_reviewed": [],
            "artifact_sources": [],
            "target_hypothesis": "h2", "verdict": "APPROVE",
            "anti_gaming": True,
        },
    ]

    selected, score = selector.select_best_of_n(candidates)
    assert selected["plan_id"] == "clean"  # anti-gaming plan loses despite same verdict


def test_3_to_1_pair_mixing_uses_real_labels_only(tmp_db):
    """Verify that pair building uses only real logged outcomes (no synthetic labels)."""
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    # Insert only real verdict events
    _insert_review_verdict(
        mempalace,
        {"verdict": "APPROVE", "reviewer": "epsilon", "evidence_summary": "+real"},
        event_id="evt_real_1",
    )
    _insert_review_verdict(
        mempalace,
        {"verdict": "REJECT", "reviewer": "delta", "evidence_summary": "-real"},
        event_id="evt_real_2",
    )

    verdicts = logger.fetch_review_verdicts()
    builder = orch_rm.PairBuilder(logger)
    builder.collect_plans_from_verdicts(verdicts)

    # All plans must come from real event IDs (no synthetic IDs like "plan_synthetic_1")
    for plan in builder.good_plans + builder.bad_plans:
        assert plan["plan_id"].startswith("evt_"), f"Synthetic plan ID: {plan['plan_id']}"

    pairs = builder.build_pairs(ratio=0.25)
    for z_w, z_l in pairs:
        assert z_w["plan_id"].startswith("evt_")
        assert z_l["plan_id"].startswith("evt_")


def test_bt_scorer_sane_score_range(tmp_db):
    """Verify BT scores stay in a sane bounded range with realistic feature values."""
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    # Insert review verdict events with realistic feature values
    _insert_review_verdict(
        mempalace,
        {"verdict": "APPROVE", "reviewer": "alpha", "evidence_summary": "+P&L",
         "hypothesis": "h1", "files_reviewed": ["signals.py", "gates.py"],
         "artifact_sources": ["evt_1", "evt_2"]},
        event_id="evt_good",
    )
    _insert_review_verdict(
        mempalace,
        {"verdict": "REJECT", "reviewer": "beta", "evidence_summary": "-fail",
         "hypothesis": "h2", "files_reviewed": [],
         "artifact_sources": []},
        event_id="evt_bad",
    )

    verdicts = logger.fetch_review_verdicts()
    builder = orch_rm.PairBuilder(logger)
    builder.collect_plans_from_verdicts(verdicts)

    scorer = orch_rm.BTScorer(builder.good_plans, builder.bad_plans)

    # Test good plan score is finite and reasonable
    good_plan = {
        "plan_id": "good_test", "from_agent": "alpha", "task_type": "review_verdict",
        "slot_assignments": {"alpha": "review"},
        "files_reviewed": ["signals.py", "gates.py"],
        "artifact_sources": ["evt_1", "evt_2"],
        "target_hypothesis": "h1", "verdict": "APPROVE",
    }
    good_score = scorer.score_plan(good_plan)
    assert math.isfinite(good_score), f"Good score should be finite, got {good_score}"
    assert abs(good_score) < 1000, f"Good score should be < 1000, got {good_score}"

    # Test bad plan score is finite and reasonable
    bad_plan = {
        "plan_id": "bad_test", "from_agent": "beta", "task_type": "review_verdict",
        "slot_assignments": {},
        "files_reviewed": [],
        "artifact_sources": [],
        "target_hypothesis": "h2", "verdict": "REJECT",
    }
    bad_score = scorer.score_plan(bad_plan)
    assert math.isfinite(bad_score), f"Bad score should be finite, got {bad_score}"
    assert abs(bad_score) < 1000, f"Bad score should be < 1000, got {bad_score}"

    # Good plan should score higher than bad plan
    assert good_score > bad_score, f"Good score ({good_score}) should exceed bad score ({bad_score})"


def test_fetch_review_verdicts_finds_all_events(tmp_db):
    """Verify that fetch_review_verdicts finds all review.verdict events from the DB."""
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    # Insert 5 review verdict events with various statuses
    for i in range(5):
        _insert_review_verdict(
            mempalace,
            {"verdict": "APPROVE" if i % 2 == 0 else "REJECT",
             "reviewer": f"reviewer_{i}", "evidence_summary": f"+/- evidence {i}"},
            event_id=f"evt_{i:03d}",
        )

    verdicts = logger.fetch_review_verdicts()
    assert len(verdicts) == 5, f"Expected 5 verdicts, got {len(verdicts)}"


# ---------------------------------------------------------------------------
# Settled-trade reward wiring tests (net-positive rewarded, net-negative punished)
# ---------------------------------------------------------------------------


def _ensure_orders_table(kalshi):
    kalshi.executescript(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, price_cents REAL,
            contracts REAL, fees_dollars REAL, pnl_dollars REAL, edge REAL,
            minutes_left REAL, ts TEXT, status TEXT
        );
        """
    )


def _insert_settled_order(kalshi, order_id, ticker, side, price, contracts,
                          fees, pnl, edge=0.0, minutes_left=10.0):
    _ensure_orders_table(kalshi)
    kalshi.execute(
        "INSERT INTO orders (id, ticker, side, price_cents, contracts, fees_dollars, "
        "pnl_dollars, edge, minutes_left, ts, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'settled')",
        (order_id, ticker, side, price, contracts, fees, pnl, edge,
         minutes_left, "2026-12-27 04:00:00"),
    )
    kalshi.commit()


def test_fetch_settled_trades(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    _insert_settled_order(kalshi, 1, "KXBTC15M-T1", "yes", 30, 10.0, 0.1, 7.0, edge=12.0, minutes_left=8.0)
    _insert_settled_order(kalshi, 2, "KXBTC15M-T2", "no", 25, 20.0, 0.2, -5.2, edge=4.0, minutes_left=5.0)

    trades = logger.fetch_settled_trades()
    assert len(trades) == 2
    assert trades[0]["trade_id"] == 1
    assert trades[0]["pnl_dollars"] == 7.0
    assert trades[0]["claimed_edge_cents"] == 12.0
    assert trades[1]["pnl_dollars"] == -5.2


def test_collect_plans_from_trades_classifies_by_net_pnl(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    _insert_settled_order(kalshi, 1, "T1", "yes", 30, 10.0, 0.1, 7.0, edge=12.0)
    _insert_settled_order(kalshi, 2, "T2", "no", 25, 20.0, 0.2, -5.2, edge=4.0)
    _insert_settled_order(kalshi, 3, "T3", "yes", 40, 10.0, 0.1, 0.0, edge=2.0)
    _insert_settled_order(kalshi, 4, "T4", "yes", 30, 10.0, 0.1, 2.0, edge=None)
    trades = logger.fetch_settled_trades()

    builder = orch_rm.PairBuilder(logger)
    builder.collect_plans_from_trades(trades)
    # T3 is break-even (neutral) and T4 has a null claimed edge (excluded from
    # BT pair training to avoid the wrong-sign claimed_edge weight).
    assert len(builder.good_plans) == 1
    assert len(builder.bad_plans) == 1
    assert builder.good_plans[0]["net_pnl_cents"] == 700.0
    assert builder.bad_plans[0]["net_pnl_cents"] == -520.0


def test_reward_settled_trades_rewards_wins_punishes_losses(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    _insert_settled_order(kalshi, 1, "T1", "yes", 30, 10.0, 0.1, 7.0, edge=12.0)
    _insert_settled_order(kalshi, 2, "T2", "no", 25, 20.0, 0.2, -5.2, edge=4.0)
    _insert_settled_order(kalshi, 3, "T3", "yes", 40, 10.0, 0.1, 0.0, edge=2.0)
    trades = logger.fetch_settled_trades()

    summary = orch_rm.reward_settled_trades(trades)
    assert summary["n_trades"] == 3
    assert summary["n_z_w"] == 1
    assert summary["n_z_l"] == 1
    assert summary["n_neutral"] == 1
    by_id = {r["trade_id"]: r for r in summary["trades"]}
    assert by_id[1]["z_class"] == "z_w"
    # +$7.00 win -> magnitude capped at 5.0 -> +5.0 (symmetric with the loss cap)
    assert by_id[1]["reward_score"] == orch_rm.REWARD_TRADE_NET_POSITIVE * 5.0
    assert by_id[2]["z_class"] == "z_l"
    assert by_id[2]["is_bad"] is True
    # -$5.20 loss: -5.0 magnitude + -8.0 EV calibration guard (claimed edge 4c
    # but realized negative P&L)
    assert "trade_net_negative" in by_id[2]["reasons"]
    assert "ev_calibration_guard" in by_id[2]["reasons"]
    assert by_id[2]["reward_score"] == (
        orch_rm.PENALTY_TRADE_NET_NEGATIVE * 5.0 + orch_rm.PENALTY_EV_CALIBRATION_GUARD
    )
    assert by_id[3]["z_class"] == "neutral"
    assert by_id[3]["reward_score"] == 0.0
    assert summary["total_reward"] == by_id[1]["reward_score"] + by_id[2]["reward_score"]


def test_penalty_classifier_trade_outcome_rewards_and_penalties():
    classifier = orch_rm.PenaltyClassifier()

    is_bad, score, reasons = classifier.classify({"plan_id": "t1", "net_pnl_cents": 120.0})
    assert is_bad is False
    assert math.isclose(score, orch_rm.REWARD_TRADE_NET_POSITIVE * 1.2)
    assert "trade_net_positive" in reasons

    is_bad, score, reasons = classifier.classify({"plan_id": "t2", "net_pnl_cents": -50.0})
    assert is_bad is True
    assert "trade_net_negative" in reasons
    assert math.isclose(score, orch_rm.PENALTY_TRADE_NET_NEGATIVE * 0.5)

    is_bad, score, reasons = classifier.classify({"plan_id": "t3", "net_pnl_cents": 0.0})
    assert is_bad is False
    assert score == 0.0
    assert reasons == []

    # Claimed positive EV with realized negative P&L fires the calibration guard
    is_bad, score, reasons = classifier.classify(
        {"plan_id": "t4", "net_pnl_cents": -50.0,
         "claimed_net_ev_cents": 10.0, "realized_pnl": -0.5}
    )
    assert is_bad is True
    assert "ev_calibration_guard" in reasons
    assert math.isclose(
        score,
        orch_rm.PENALTY_TRADE_NET_NEGATIVE * 0.5 + orch_rm.PENALTY_EV_CALIBRATION_GUARD,
    )


def test_bt_scorer_ranks_net_positive_trades_above_net_negative(tmp_db):
    mempalace, kalshi, _, _ = tmp_db
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    _insert_settled_order(kalshi, 1, "T1", "yes", 30, 10.0, 0.1, 7.0, edge=20.0)
    _insert_settled_order(kalshi, 2, "T2", "yes", 35, 10.0, 0.1, 6.0, edge=18.0)
    _insert_settled_order(kalshi, 3, "T3", "yes", 25, 20.0, 0.2, -5.0, edge=4.0)
    _insert_settled_order(kalshi, 4, "T4", "yes", 28, 20.0, 0.2, -4.0, edge=6.0)
    trades = logger.fetch_settled_trades()

    builder = orch_rm.PairBuilder(logger)
    builder.collect_plans_from_trades(trades)
    scorer = orch_rm.BTScorer(builder.good_plans, builder.bad_plans)

    good_scores = [scorer.score_plan(p) for p in builder.good_plans]
    bad_scores = [scorer.score_plan(p) for p in builder.bad_plans]
    assert sum(good_scores) / len(good_scores) > sum(bad_scores) / len(bad_scores)
    assert scorer.preference_probability(good_scores[0], bad_scores[0]) > 0.5


def test_pipeline_wires_settled_trade_rewards(tmp_db):
    mempalace, kalshi, mempalace_db, kalshi_db = tmp_db
    _insert_settled_order(kalshi, 1, "KXBTC15M-T1", "yes", 30, 10.0, 0.1, 7.0, edge=12.0)
    _insert_settled_order(kalshi, 2, "KXBTC15M-T2", "no", 25, 20.0, 0.2, -5.2, edge=4.0)

    with patch.object(orch_rm, "MEMPALACE_DB", mempalace_db), patch.object(
        orch_rm, "KALSHI_DB", kalshi_db
    ):
        result = orch_rm.run_orch_rm_pipeline()

    assert result["trades_fetched"] == 2
    assert result["trade_z_w"] == 1
    assert result["trade_z_l"] == 1


def test_log_plan_record_events_do_not_overwrite_each_other(tmp_db):
    """events has UNIQUE(origin_replica, origin_seq) in the real DB; a constant
    origin_seq=1 overwrote previous orch_rm.plan events (7 artifacts vs 1 event,
    measured 2026-12-27). Two log_plan_record calls must persist two events."""
    mempalace, kalshi, _, _ = tmp_db
    mempalace.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS test_origin_seq_idx "
        "ON events(origin_replica, origin_seq)"
    )
    mempalace.commit()
    logger = orch_rm.ArtifactLogger.__new__(orch_rm.ArtifactLogger)
    logger.mempalace_conn = mempalace
    logger.kalshi_conn = kalshi

    logger.log_plan_record("p1", {"a": "alpha"}, "review_verdict", "h1", "APPROVE", ["e1"])
    logger.log_plan_record("p2", {"a": "beta"}, "review_verdict", "h2", "APPROVE", ["e2"])

    rows = mempalace.execute(
        "SELECT id FROM events WHERE type='orch_rm.plan'"
    ).fetchall()
    assert len(rows) == 2
