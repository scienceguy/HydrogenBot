"""Eta 2026-12-05: repo-side guards for the n8n webhook parity check (D2/D3).

The live-state half of scripts/check_n8n_workflow_parity.py needs a running
n8n, so these tests pin the REPO half offline: which workflow files declare a
webhook, which of them are active, and how n8n's two discriminating 404 bodies
are classified. A flag flipped in the repo without a matching live change fails
here; scripts/check_n8n_workflow_parity.py (scheduled job) catches the other
direction. Both bodies below are quoted verbatim from the live instance.
"""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.check_n8n_workflow_parity as parity  # noqa: E402

WORKFLOWS_DIR = Path(__file__).resolve().parents[1] / "n8n" / "workflows"

# Verbatim from http://127.0.0.1:5678/webhook/<path> on 2026-12-05.
BODY_REGISTERED = (
    '{"code":404,"message":"This webhook is not registered for GET requests. '
    'Did you mean to make a POST request?","stacktrace":"..."}')
BODY_FREE = (
    '{"code":404,"message":"The requested webhook \\"GET superbot-backtest\\" '
    'is not registered.","hint":"The workflow must be active for a URL to be '
    'listed here."}')


def load_all():
    out = {}
    for path in sorted(WORKFLOWS_DIR.glob("*.json")):
        with open(path, encoding="utf-8") as handle:
            out[path.name] = json.load(handle)
    return out


def test_gate_workflow_files_have_a_name_and_a_bool_active_flag():
    for fname, workflow in load_all().items():
        assert workflow.get("name"), fname
        assert isinstance(workflow.get("active"), bool), fname


def test_the_active_set_is_pinned():
    """D3: a repo flag flipped without a live change must fail here."""
    active = sorted(f for f, w in load_all().items() if w.get("active"))
    assert active == [
        "superbot-backtest.json",
        "superbot-control.json",
        "superbot-coordinate.json",
        "superbot-critical-alert.json",
        "superbot-data-collect.json",
        "superbot-monitor.json",
        "superbot-trade.json",
    ]


def test_every_active_file_declares_a_webhook_path():
    for fname, workflow in load_all().items():
        if not workflow.get("active"):
            continue
        paths = parity.webhook_paths(workflow)
        assert paths, "%s is active but declares no webhook path" % fname


def test_active_paths_are_the_measured_seven():
    paths = sorted(
        p for w in load_all().values() if w.get("active")
        for p in parity.webhook_paths(w))
    assert paths == [
        "superbot-backtest", "superbot-collect", "superbot-control",
        "superbot-coordinate", "superbot-critical-alert", "superbot-monitor",
        "superbot-trade",
    ]


def test_no_workflow_file_targets_the_dead_job_bridge_port():
    """D1: 18711 is dead (no listener); 18712 is the authoritative port."""
    for fname, workflow in load_all().items():
        text = json.dumps(workflow)
        assert "18711" not in text, "%s still references the dead port" % fname


def test_classifier_separates_registered_from_free():
    assert parity._is_registered(BODY_REGISTERED, 404) is True
    assert parity._is_registered(BODY_FREE, 404) is False


@pytest.mark.parametrize("active,live,expected", [
    (True, "registered", "ok"),
    (True, "free", "FAIL-active-but-free"),
    (False, "free", "ok"),
    (False, "registered", "FAIL-inactive-but-live"),
])
def test_evaluate_rules(active, live, expected):
    rows = [{"file": "f.json", "name": "n", "active": active,
             "path": "superbot-x", "live": live}]
    _rows, failures = parity.evaluate(rows)
    assert rows[0]["verdict"] == expected
    assert bool(failures) is expected.startswith("FAIL")


def test_a_known_blocked_path_is_reported_not_failed():
    rows = [{"file": "f.json", "name": "n", "active": True,
             "path": "superbot-backtest", "live": "free"}]
    _rows, failures = parity.evaluate(rows, {"superbot-backtest": "evidence"})
    assert failures == []
    assert rows[0]["verdict"] == "blocked-known"
    assert "evidence" in rows[0]["reason"]


def test_known_blocked_only_names_paths_the_repo_declares():
    """A stale block entry would hide a real divergence."""
    declared = {
        p for w in load_all().values() for p in parity.webhook_paths(w)}
    assert set(parity.KNOWN_BLOCKED) <= declared


def test_no_duplicate_webhook_paths_across_repo_files():
    seen = {}
    for fname, workflow in load_all().items():
        for path in parity.webhook_paths(workflow):
            assert path not in seen, "%s and %s both claim %s" % (
                seen[path], fname, path)
            seen[path] = fname