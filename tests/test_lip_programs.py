"""Tests for scripts/lip_programs.py -- reward-surface snapshot, no network.

Fixtures are recorded responses (tests/fixtures/lip_*). Everything the module
does with them is pure: pagination handling, normalization, family flags, and
the evidence-plane-only write guard.
"""
import datetime
import json
from pathlib import Path

import pytest

from scripts import lip_programs as lip

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="module")
def kalshi_page():
    return json.loads((FIXTURES / "lip_kalshi_programs.json").read_text())


@pytest.fixture(scope="module")
def poly_page():
    return json.loads((FIXTURES / "lip_poly_rewards_page.json").read_text())


# ------------------------------------------------------------ pagination ----
def test_kalshi_pagination_follows_next_cursor(monkeypatch):
    pages = [
        {"incentive_programs": [{"market_ticker": "A"}], "next_cursor": "c1"},
        {"incentive_programs": [{"market_ticker": "B"}], "next_cursor": ""},
    ]
    calls = []

    def fake_get(url, params):
        calls.append(params)
        return pages[len(calls) - 1]

    monkeypatch.setattr(lip, "_get", fake_get)
    rows = lip.kalshi_programs()
    assert [r["market_ticker"] for r in rows] == ["A", "B"]
    assert calls[0] == {"status": "active", "type": "liquidity", "limit": 10000}
    assert calls[1]["cursor"] == "c1"


def test_kalshi_pagination_stops_on_empty_cursor(monkeypatch):
    monkeypatch.setattr(lip, "_get", lambda url, params: {
        "incentive_programs": [{"market_ticker": "A"}], "next_cursor": ""})
    assert len(lip.kalshi_programs()) == 1


def test_poly_pagination_stops_at_lte_marker(monkeypatch):
    """next_cursor 'LTE=' marks the last page: no extra request."""
    pages = [
        {"data": [{"condition_id": "0x1"}], "next_cursor": "NTAw"},
        {"data": [{"condition_id": "0x2"}], "next_cursor": "LTE="},
    ]
    calls = []

    def fake_get(url, params):
        calls.append(params)
        return pages[len(calls) - 1]

    monkeypatch.setattr(lip, "_get", fake_get)
    rows = lip.poly_rewards()
    assert len(rows) == 2
    assert len(calls) == 2  # LTE= stops the loop, no third call
    assert calls[1] == {"next_cursor": "NTAw"}


def test_poly_pagination_returns_first_page_when_cursor_empty(monkeypatch):
    monkeypatch.setattr(lip, "_get", lambda url, params: {"data": [], "next_cursor": ""})
    assert lip.poly_rewards() == []


# ---------------------------------------------------------- normalization ---
def test_normalize_kalshi_denominator(kalshi_page):
    rows = lip.normalize_kalshi(kalshi_page["incentive_programs"], [])
    first = kalshi_page["incentive_programs"][0]
    days = lip._days(first["start_date"], first["end_date"])
    expect = first["period_reward"] / days / 10000.0
    assert rows[0]["reward_per_day_usd"] == pytest.approx(expect)
    assert rows == sorted(rows, key=lambda r: -r["reward_per_day_usd"])
    assert rows[0]["venue"] == "kalshi"
    assert rows[0]["sample_cadence"] == "1s_walking_book"


def test_normalize_kalshi_days_span(kalshi_page):
    rows = lip.normalize_kalshi(kalshi_page["incentive_programs"], [])
    assert all(0 < r["period_days"] <= 7 for r in rows)


def test_normalize_kalshi_zero_days_no_crash():
    prog = [{"market_ticker": "X", "series_ticker": "KXBTC15M",
             "period_reward": 1000, "start_date": "2026-12-04T00:00:00Z",
             "end_date": "2026-12-04T00:00:00Z"}]
    rows = lip.normalize_kalshi(prog, [])
    assert rows[0]["reward_per_day_usd"] == 0.0


def test_normalize_poly_joins_clob_params(poly_page):
    cid = poly_page["data"][0]["condition_id"]
    clob = {cid: {"mos": 5, "mts": 0.01, "mbf": None, "tbf": None,
                  "r": {"mi": 100, "ma": 3.5}}}
    rows = lip.normalize_poly(poly_page["data"], clob)
    row = rows[0]
    assert row["venue"] == "polymarket"
    assert row["min_order_size"] == 5
    assert row["min_tick"] == 0.01
    assert row["reward_per_day_usd"] == pytest.approx(
        float(poly_page["data"][0]["total_daily_rate"]))
    assert row["sample_cadence"] == "60s_random_sample"
    assert row["max_spread_cents"] == pytest.approx(3.5)


def test_normalize_poly_without_params_keeps_rate(poly_page):
    rows = lip.normalize_poly(poly_page["data"], {})
    assert rows[0]["min_order_size"] is None
    assert rows[0]["reward_per_day_usd"] > 0


# ----------------------------------------------------------- family flags ---
def test_family_flags_crypto_and_15m():
    assert lip.family_flags("KXBTC15M") == "15m,crypto"
    assert lip.family_flags("KXETH") == "crypto"


def test_family_flags_commodity():
    assert lip.family_flags("KXAKCRUDEOIL") == "commodity"
    assert lip.family_flags("KXNDKOIL") == "commodity"


def test_family_flags_perp():
    assert lip.family_flags("KXBTCPERP") == "perp,crypto"


def test_family_flags_empty_for_unrelated_series():
    assert lip.family_flags("KXMSCATFISH") == ""
    assert lip.family_flags("") == ""


# --------------------------------------------------------- write contract ---
def test_write_surface_writes_only_inside_out(tmp_path):
    rows = [{"venue": "kalshi", "reward_per_day_usd": 1.0}]
    json_path, csv_path = lip.write_surface(rows, tmp_path, "reward_surface")
    payload = json.loads(json_path.read_text())
    assert payload["count"] == 1
    assert payload["rows"][0]["venue"] == "kalshi"
    assert csv_path.exists()
    assert csv_path.read_text().splitlines()[0].startswith("reward_per_day_usd,venue")


def test_write_surface_uses_utc_date(tmp_path):
    path, _ = lip.write_surface([], tmp_path, "reward_surface")
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    assert path.name == "reward_surface_" + today + ".json"


def test_write_surface_empty_rows_no_csv(tmp_path):
    path, csv_path = lip.write_surface([], tmp_path, "reward_surface")
    assert json.loads(path.read_text())["count"] == 0
    assert not csv_path.exists()


# --------------------------------------------------------- DRY_RUN parity --
def test_normalization_is_dry_run_independent(kalshi_page, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    dry = lip.normalize_kalshi(kalshi_page["incentive_programs"], [])
    monkeypatch.delenv("DRY_RUN")
    wet = lip.normalize_kalshi(kalshi_page["incentive_programs"], [])
    assert dry == wet  # the surface snapshot never depends on the execution mode


def test_module_has_no_write_calls():
    """Read-only contract: no order/venue-write verb appears in the source."""
    src = (Path(lip.__file__)).read_text()
    for verb in ("place_order", "create_order", "POST", "batch_orders"):
        assert verb not in src