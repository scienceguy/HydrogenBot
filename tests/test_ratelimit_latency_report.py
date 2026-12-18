"""S-31: count slow-but-200 responses, not only venue 429s."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import ratelimit_tokens as rt  # noqa: E402


def test_latency_by_path_counts_served_responses_only():
    rows = [
        # A served GET with three samples: one fast, one over 500ms, one over 1s.
        {"method": "GET", "path": "/markets", "status": 200, "latency_ms": 20.0},
        {"method": "GET", "path": "/markets", "status": 200, "latency_ms": 640.0},
        {"method": "GET", "path": "/markets", "status": 200, "latency_ms": 1400.0},
        # A cache hit is not a served request and must not make the venue look fast.
        {"method": "GET", "path": "/markets", "status": 200, "cache_hit": True,
         "latency_ms": 0.0},
        # A 429 is a served response and must be counted even if it is fast.
        {"method": "POST", "path": "/portfolio/orders", "status": 429,
         "latency_ms": 12.0},
        # A legacy/untimed row still counts, but contributes no percentile.
        {"method": "GET", "path": "/events", "status": 200},
    ]
    got = rt._latency_by_path(rows)
    m = got["GET /markets"]
    assert m["n"] == 3 and m["slow"] == 2 and m["very_slow"] == 1, m
    assert m["n429"] == 0, m
    o = got["POST /portfolio/orders"]
    assert o["n"] == 1 and o["n429"] == 1 and o["lat"] == [12.0], o
    assert got["GET /events"]["n"] == 1 and got["GET /events"]["lat"] == []


def test_percentile_is_nearest_rank_and_survives_empty():
    assert rt._percentile_nearest_rank([], 0.95) is None
    assert rt._percentile_nearest_rank([None], 0.95) is None
    # nearest-rank, not interpolation: p95 of two observations is the larger.
    assert rt._percentile_nearest_rank([1.0, 2.0], 0.95) == 2.0
    assert rt._percentile_nearest_rank([10.0, 1.0, 2.0], 0.5) == 2.0