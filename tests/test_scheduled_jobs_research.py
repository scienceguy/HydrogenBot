"""Tests for the research-round row in scripts/scheduled_jobs.py: the durable
research cadence the goal's research mandate needs (Epsilon, 2026-12-05)."""
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "scheduled_jobs.py"
_spec = importlib.util.spec_from_file_location("scheduled_jobs", SCRIPT)
sj = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sj)


def test_research_round_row_exists_with_durable_cadence():
    row = next(j for j in sj.JOBS if j[0] == "research-round")
    name, argv, every_s, offset_s, timeout_s = row
    assert argv[0] == "scripts/research_round.py"
    assert "--queries-file" in argv and "scripts/research_queries.txt" in argv
    assert argv[-1] == "--artifact"          # lands the round to MemPalace
    assert every_s == 3600 and offset_s == 300 and timeout_s == 900


def test_research_round_alert_summary_carries_round_identity():
    result = {"tag": "2026-12-05T01:00:00Z", "queries": ["q"] * 10, "served": [],
              "failures": []}
    summary = sj._alert_summary("research-round", result, "research")
    assert summary["reason"] == "no research tool served this round"
    assert summary["served"] == 0 and summary["queries"] == 10
    assert summary["tag"] == "2026-12-05T01:00:00Z"


def test_research_round_alert_type():
    assert sj._alert_type_from_job("research-round", {}) == "research"