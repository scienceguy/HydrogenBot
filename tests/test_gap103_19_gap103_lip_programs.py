#!/usr/bin/env python3
"""GAP103-19: uncovered-surface tests for scripts/lip_programs.py.

GAP64-09 pins kalshi_schedules / poly_market_params / normalize_kalshi /
normalize_poly / family_flags / _days; test_lip_programs pins the two paginated
fetchers and the basic write_surface contract. This file covers what those do
not: _summary maths, write_surface JSON/CSV payload detail (sorted header, None
-> "", multiple rows, exactly two files), _in_schedules' empty-list and
series-only branches, and main() end-to-end under --out (truncation,
top-enrich enrichment, per-venue failure tolerance, exit 0, nested --out dir).

Characterization note: with --out both surfaces share the stem and UTC date,
so the Poly write is second and its reward_surface_<date>.json/csv wins; the
tests pin that observed layout rather than fixing it.

Pure fixtures, monkeypatched fetchers, no network/keys/services. DRY-only,
ASCII, compile-clean.
"""

import csv
import datetime
import importlib.util
import json
import pathlib
import urllib.error

import pytest


_SCRIPT = (pathlib.Path(__file__).resolve().parents[1] / "scripts"
           / "lip_programs.py")


def _load():
    spec = importlib.util.spec_from_file_location(
        "lip_programs_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def lip():
    return _load()


def _kalshi_row(**kw):
    base = {
        "market_ticker": "KXBTC15M-1",
        "series_ticker": "KXBTC15M",
        "period_reward": 50000,
        "start_date": "2026-12-30T00:00:00Z",
        "end_date": "2026-12-31T00:00:00Z",
        "target_size_fp": "100",
        "discount_factor_bps": 50,
    }
    base.update(kw)
    return base


def _poly_market(cid, rate, question="Will BTC be above 100000 in 15m?"):
    return {
        "condition_id": cid,
        "question": question,
        "total_daily_rate": rate,
        "rewards_min_size": "50",
        "rewards_max_spread": "0.02",
        "rewards_config": [{"rate_per_day": 0.0, "start_date": "2026-12-30",
                            "end_date": "2026-12-31"}],
    }


def _clob(cid, mos="10", mts="0.01"):
    return {cid: {"r": {}, "mos": mos, "mts": mts, "mbf": 0, "tbf": 2}}


def _run_main(lip, monkeypatch, out, fetchers=(), extra=()):
    for name, value in fetchers:
        monkeypatch.setattr(lip, name, value)
    return lip.main(["--out", str(out), *extra])


def _surface_json(tmp_path):
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    return json.loads((tmp_path / ("reward_surface_" + today + ".json")).read_text())


# --- _summary -------------------------------------------------------------


def test_summary_zero_rows(lip):
    assert lip._summary([], "kalshi") == (
        "kalshi: rows=0 paying=0 total_usd_per_day=0 "
        "family_flagged=0 family_usd_per_day=0")


def test_summary_counts_paying_families_and_rounds(lip):
    rows = [
        {"reward_per_day_usd": 100.4, "family": "perp"},
        {"reward_per_day_usd": 0.6, "family": ""},
        {"reward_per_day_usd": -50.0, "family": "crypto"},
        {"reward_per_day_usd": 0.0, "family": "15m"},
    ]
    # paying = strictly > 0; the negative and zero rows count in rows but not
    # in paying/total/family
    assert lip._summary(rows, "polymarket") == (
        "polymarket: rows=4 paying=2 total_usd_per_day=101 "
        "family_flagged=1 family_usd_per_day=100")


# --- write_surface payload detail ------------------------------------------


def test_write_surface_json_and_csv_payload_detail(lip, tmp_path):
    rows = [
        {"a": 1, "b": None, "c": 0.0},
        {"a": 2, "b": 3, "c": None},
    ]
    json_path, csv_path = lip.write_surface(rows, tmp_path, "reward_surface")
    payload = json.loads(json_path.read_text())
    assert set(payload) == {"fetched_at", "count", "rows"}
    assert payload["count"] == 2
    assert payload["rows"] == rows
    datetime.datetime.fromisoformat(
        payload["fetched_at"].replace("Z", "+00:00"))
    with csv_path.open(newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == ["a", "b", "c"]  # sorted(rows[0])
        assert list(reader) == [
            {"a": "1", "b": "", "c": "0.0"},
            {"a": "2", "b": "3", "c": ""},
        ]


def test_write_surface_creates_only_json_and_csv(lip, tmp_path):
    json_path, csv_path = lip.write_surface([{"x": 1}], tmp_path, "s")
    assert json_path.parent == tmp_path and csv_path.parent == tmp_path
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [json_path.name, csv_path.name])


# --- _in_schedules branches via normalize_kalshi ----------------------------


def test_in_schedules_empty_list_false(lip):
    rows = lip.normalize_kalshi([_kalshi_row()], [])
    assert len(rows) == 1
    assert rows[0]["in_schedules"] is False


def test_in_schedules_series_only_match(lip):
    schedules = [
        {"series_ticker": "OTHER", "event_ticker": "EVT-OTHER"},
        {"series_ticker": "KXBTC15M", "event_ticker": "EVT-OTHER"},
    ]
    assert lip.normalize_kalshi([_kalshi_row()], schedules)[0]["in_schedules"] is True


def test_normalize_kalshi_family_from_any_ticker(lip):
    row = _kalshi_row(series_ticker="KXBTC15M-PERP",
                      event_ticker="", market_ticker="")
    assert lip.normalize_kalshi([row], [])[0]["family"] == "perp,15m,crypto"


# --- main() end-to-end under --out ------------------------------------------




def test_main_happy_path_writes_surface_and_summaries(lip, tmp_path, monkeypatch,
                                                     capsys):
    prows = [_poly_market("0xaaa", 2.5), _poly_market("0xbbb", 1.25)]
    calls = []

    def fake_clob(cid):
        calls.append(cid)
        return _clob(cid)[cid]

    rc = _run_main(
        lip, monkeypatch, tmp_path,
        fetchers=[("kalshi_programs", lambda: [_kalshi_row()]),
                  ("kalshi_schedules", lambda: []),
                  ("poly_rewards", lambda: prows),
                  ("poly_market_params", fake_clob)])
    out = capsys.readouterr()
    assert rc == 0
    assert calls == ["0xaaa", "0xbbb"]  # top 25 by rate, all enriched
    payload = _surface_json(tmp_path)
    # characterization: --out shares stem+date, Poly is written last and wins
    assert payload["count"] == 2
    assert [r["market_id"] for r in payload["rows"]] == ["0xaaa", "0xbbb"]
    by_id = {r["market_id"]: r for r in payload["rows"]}
    assert by_id["0xaaa"]["min_order_size"] == "10"
    assert by_id["0xaaa"]["min_tick"] == "0.01"
    assert by_id["0xaaa"]["maker_fee_bps"] == 0
    assert by_id["0xaaa"]["taker_fee_bps"] == 2
    assert by_id["0xaaa"]["reward_per_day_usd"] == 2.5
    assert by_id["0xaaa"]["venue"] == "polymarket"
    assert "kalshi: rows=1 paying=1 total_usd_per_day=5" in out.out
    assert "polymarket: rows=2 paying=2 total_usd_per_day=4" in out.out
    assert "wrote" in out.out


def test_main_top_enrich_limits_clob_calls(lip, tmp_path, monkeypatch, capsys):
    prows = [_poly_market("0xhigh", 9.0), _poly_market("0xmid", 5.0),
             _poly_market("0xlow", 1.0)]
    calls = []

    def fake_clob(cid):
        calls.append(cid)
        return _clob(cid, mos="7", mts="0.05")[cid]

    rc = _run_main(
        lip, monkeypatch, tmp_path,
        fetchers=[("kalshi_programs", lambda: []),
                  ("kalshi_schedules", lambda: []),
                  ("poly_rewards", lambda: prows),
                  ("poly_market_params", fake_clob)],
        extra=["--top-enrich", "1"])
    assert rc == 0
    assert calls == ["0xhigh"]  # highest rate only
    by_id = {r["market_id"]: r for r in _surface_json(tmp_path)["rows"]}
    assert by_id["0xhigh"]["min_order_size"] == "7"
    assert by_id["0xmid"]["min_order_size"] is None
    assert by_id["0xlow"]["min_tick"] is None


def test_main_max_poly_rows_truncates_before_enrichment(lip, tmp_path,
                                                       monkeypatch, capsys):
    prows = [_poly_market("0x%d" % i, float(i + 1)) for i in range(5)]
    calls = []

    def fake_clob(cid):
        calls.append(cid)
        return _clob(cid)[cid]

    rc = _run_main(
        lip, monkeypatch, tmp_path,
        fetchers=[("kalshi_programs", lambda: []),
                  ("kalshi_schedules", lambda: []),
                  ("poly_rewards", lambda: prows),
                  ("poly_market_params", fake_clob)],
        extra=["--max-poly-rows", "2", "--top-enrich", "5"])
    assert rc == 0
    assert calls == ["0x1", "0x0"]  # top 2 after truncation, desc by rate
    payload = _surface_json(tmp_path)
    assert payload["count"] == 2
    assert [r["market_id"] for r in payload["rows"]] == ["0x0", "0x1"]


def test_main_kalshi_failure_still_writes_poly(lip, tmp_path, monkeypatch,
                                              capsys):
    def boom():
        raise urllib.error.URLError("kalshi down")

    rc = _run_main(
        lip, monkeypatch, tmp_path,
        fetchers=[("kalshi_programs", boom),
                  ("kalshi_schedules", lambda: []),
                  ("poly_rewards", lambda: [_poly_market("0xaaa", 2.6)]),
                  ("poly_market_params", lambda cid: _clob(cid)[cid])])
    err = capsys.readouterr()
    assert rc == 0
    assert "kalshi fetch failed:" in err.err
    assert "kalshi: rows=0 paying=0 total_usd_per_day=0" in err.out
    assert "polymarket: rows=1 paying=1 total_usd_per_day=3" in err.out


def test_main_poly_failure_writes_empty_poly_json(lip, tmp_path, monkeypatch,
                                                 capsys):
    def boom():
        raise urllib.error.URLError("poly down")

    rc = _run_main(
        lip, monkeypatch, tmp_path,
        fetchers=[("kalshi_programs", lambda: [_kalshi_row()]),
                  ("kalshi_schedules", lambda: []),
                  ("poly_rewards", boom),
                  ("poly_market_params", lambda cid: _clob(cid)[cid])])
    err = capsys.readouterr()
    assert rc == 0
    assert "polymarket fetch failed:" in err.err
    assert "kalshi: rows=1 paying=1 total_usd_per_day=5" in err.out
    assert "polymarket: rows=0 paying=0 total_usd_per_day=0" in err.out
    # Poly is written second and overwrites the shared --out JSON with count 0
    assert _surface_json(tmp_path)["count"] == 0


def test_main_both_failures_write_empty_json_and_no_csv(lip, tmp_path,
                                                       monkeypatch, capsys):
    def boom():
        raise urllib.error.URLError("both down")

    rc = _run_main(
        lip, monkeypatch, tmp_path,
        fetchers=[("kalshi_programs", boom),
                  ("kalshi_schedules", lambda: []),
                  ("poly_rewards", boom),
                  ("poly_market_params", lambda cid: _clob(cid)[cid])])
    err = capsys.readouterr()
    assert rc == 0
    assert "kalshi fetch failed:" in err.err
    assert "polymarket fetch failed:" in err.err
    assert "kalshi: rows=0 paying=0" in err.out
    assert "polymarket: rows=0 paying=0" in err.out
    assert _surface_json(tmp_path)["rows"] == []
    csv_name = "reward_surface_" + datetime.datetime.now(
        datetime.timezone.utc).strftime("%Y-%m-%d") + ".csv"
    assert not (tmp_path / csv_name).exists()


def test_main_creates_nested_out_dir(lip, tmp_path, monkeypatch, capsys):
    nested = tmp_path / "a" / "b"
    rc = _run_main(
        lip, monkeypatch, nested,
        fetchers=[("kalshi_programs", lambda: []),
                  ("kalshi_schedules", lambda: []),
                  ("poly_rewards", lambda: []),
                  ("poly_market_params", lambda cid: _clob(cid)[cid])])
    assert rc == 0
    assert nested.is_dir()
    assert _surface_json(nested)["count"] == 0
