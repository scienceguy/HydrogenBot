"""Tests for tools/pmus_ip_budget_probe.py - the S-6 per-IP budget measurement.

THE CONTRADICTION THESE TESTS PIN: the accepted primitives are per-process in
principle (NetHogs "groups bandwidth by process"; the level1techs
/proc/<PID>/net/dev method), but MEASURED on this host those counters are
NAMESPACE-WIDE - 50 sampled processes produced four distinct values, identical
across unrelated PIDs. So a per-PID byte attribution is fabrication, and the
probe must report the namespace rate AS the namespace rate.

The second thing they pin: the request rate is log-derived only, its funnel is
published, and a missing or unreadable log is a DISTINGUISHABLE unavailable -
never a silent zero (the silent-zero defect class this repo has already paid
for four times).
"""

import json
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import pmus_ip_budget_probe as probe  # noqa: E402


def test_a_missing_log_is_unavailable_not_zero(tmp_path):
    """The silent-zero defect class, refused: no file -> distinguishable."""
    out = probe.venue_requests_from_log(str(tmp_path / "nope.log"))
    assert out["available"] is False and "does not exist" in out["why"]


def test_the_funnel_and_rate_come_from_the_log(tmp_path):
    """lines in -> gateway matches -> req/s over the log's own span."""
    log = tmp_path / "unit.log"
    lines = []
    for i in range(10):
        lines.append("2026-12-06T06:%02d:%02d.000 GET https://gateway.polymarket.us"
                     "/v1/markets/x/bbo 200" % (i // 6, (i * 6) % 60))
    for i in range(5):
        lines.append("2026-12-06T06:%02d:00.000 something else entirely" % (i + 20))
    log.write_text("\n".join(lines) + "\n")
    out = probe.venue_requests_from_log(str(log))
    assert out["available"] is True
    assert out["lines_in"] == 15, out
    assert out["gateway_requests"] == 10, out
    assert out["log_span_s"] > 0 and out["req_per_s"] is not None, out


def test_syslog_stamped_logs_get_a_span_too(tmp_path):
    """journalctl emits 'Dec 06 06:16:09'; without it the span is 0 and the
    rate is silently None - measured on the live poly unit's journal."""
    log = tmp_path / "j.log"
    log.write_text("\n".join([
        "Dec 06 06:16:09 host python[1]: GET https://gateway.polymarket.us/v1/markets/a/bbo",
        "Dec 06 06:16:19 host python[1]: GET https://gateway.polymarket.us/v1/markets/b/bbo",
    ]) + "\n")
    out = probe.venue_requests_from_log(str(log))
    assert out["gateway_requests"] == 2 and out["log_span_s"] == 10.0, out
    assert out["req_per_s"] == 0.2, out


def test_the_bytes_are_reported_namespace_wide(monkeypatch):
    """Measured: /proc/<pid>/net/dev is namespace-wide, so the probe must say
    so rather than present a per-PID split it cannot measure."""
    calls = {"n": 0}

    def fake_counters(pid):
        calls["n"] += 1
        return (1000 * calls["n"], 2000 * calls["n"])

    monkeypatch.setattr(probe, "_net_counters", fake_counters)
    monkeypatch.setattr(probe, "candidates", lambda: [("1", "a"), ("2", "b")])
    monkeypatch.setattr(time, "sleep", lambda s: None)
    out = probe.sample(1.0)
    assert out["host_wide"]["namespace_tx_bytes_per_s"] > 0
    assert "NOT one process" in out["host_wide"]["scope"]
    assert out["candidate_count"] == 2


def test_the_ceiling_and_share_are_published(monkeypatch, capsys):
    """The share of the published per-IP ceiling is the number S-6 exists for."""
    monkeypatch.setattr(probe, "sample", lambda w: {"host_wide": {},
                                                   "candidate_pids": [],
                                                   "candidate_count": 0})
    monkeypatch.setattr(probe, "venue_requests_from_log",
                        lambda p: {"available": True, "lines_in": 10,
                                   "gateway_requests": 10,
                                   "log_span_s": 10.0, "req_per_s": 1.0})
    assert probe.main(["--window", "1", "--log", "x.log"]) == 0
    obj = json.loads(capsys.readouterr().out)
    assert obj["ceiling_per_ip_per_s"] == 20.0
    assert obj["measured_req_per_s"] == 1.0
    assert obj["share_of_ceiling"] == 0.05
    assert obj["logs"]["x.log"]["lines_in"] == 10