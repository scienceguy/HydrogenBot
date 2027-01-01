"""GAP102-18: extended audit tests for the data layer of
scripts/dryrun_growth_sim.py.

DRY-only: pure/mocked fixtures. Real pandas in tmp_path, a fake
huggingface_hub module for the download path, no network, keys, services, and
no production source edits. Parquet uses pyarrow when it imports; the shared
.venv ships pyarrow that needs NumPy 2.0 but ships NumPy 1.26.4, so when that
fault is present the tests write JSON sidecars and dispatch them through
pandas.read_parquet - the module's path selection (enriched/cache/download/
cache-hit) stays under test, and the failure is reported as environmental,
not as a load_days() defect.

Focus (the GAP102-18 target symbols): load_days, build_tickers, load_collected,
load_index_ticks, index_spot_at, repriced_against_index. The existing
test_gap100_24 / test_gap64_07 files mock pandas heavily or cover basics, so
this file pins the edges they leave open: real parquet precedence/download/cache
and multi-day concat, cent rounding and volume fallback in build_tickers,
non-finite spot/sigma, settlement-row metadata/result preference, grouping by
ticker vs series, minute sorting, string coercion in the index files, ties in
index_spot_at, and SOL asset extraction / int coercion / copy semantics in
repriced_against_index.

No RED expected: every assertion here is of documented or currently observed
behavior; the suite is run through the locked runner before any commit.
"""

from __future__ import annotations

import json
import math
import shutil
import sys
import types
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "dryrun_growth_sim.py").exists():
    REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO / "scripts"))

import dryrun_growth_sim as dgs  # noqa: E402


def _row(**kw):
    base = {
        "ticker": "T1",
        "series": "KXBTC15M",
        "minute": 1,
        "open_ts": 1_700_000_000,
        "close_ts": 1_700_000_900,
        "floor_strike": 100_000.0,
        "expiration_value": 1_700_000_900.0,
        "yes_bid": 0.45,
        "yes_ask": 0.50,
        "volume": 100,
        "spot": 100_000.0,
        "sigma_per_min": 0.5,
        "result": "yes",
    }
    base.update(kw)
    return base


def _df(*rows):
    return pd.DataFrame(list(rows))


def _pyarrow_usable() -> bool:
    """The shared .venv ships pyarrow built for NumPy 2.0 but NumPy 1.26.4,
    so `import pyarrow` raises and pandas has no parquet engine. That is an
    environment fault, not a load_days() defect; when it bites, write JSON
    sidecars and dispatch them through pandas.read_parquet so the module's
    path-selection logic stays under test."""
    try:
        import pyarrow  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.fixture(autouse=True)
def _parquet_backend(monkeypatch):
    """Hermetic parquet stand-in when pyarrow cannot import (see above)."""
    if _pyarrow_usable():
        return
    real_read = pd.read_parquet

    def fake_read_parquet(path, *args, **kwargs):
        p = Path(path)
        if p.suffix == ".json":
            return pd.read_json(p)
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(pd, "read_parquet", fake_read_parquet)


def _write_parquet(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    if _pyarrow_usable():
        pd.DataFrame(rows).to_parquet(path)
    else:
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _fake_hf(source: Path, calls):
    """A huggingface_hub stand-in that copies a local parquet and returns it."""
    mod = types.ModuleType("huggingface_hub")

    def hf_hub_download(repo_id, filename, repo_type="dataset"):
        calls.append((repo_id, filename, repo_type))
        copied = source.with_name("downloaded_source.parquet")
        shutil.copyfile(source, copied)
        return str(copied)

    mod.hf_hub_download = hf_hub_download
    return mod


# ---------------------------------------------------------------------------
# load_days
# ---------------------------------------------------------------------------


class TestLoadDays:
    def test_uses_enriched_parquet_when_available(self, tmp_path, monkeypatch):
        enriched_dir = tmp_path / "enriched"
        cache = tmp_path / "cache"
        _write_parquet(
            enriched_dir / "quote_history_2026-07-23.enriched.parquet",
            [{"src": "enriched", "value": 1}],
        )
        _write_parquet(
            cache / "quote_history_2026-07-23.parquet",
            [{"src": "cache", "value": 2}],
        )
        monkeypatch.setattr(dgs, "ENRICHED_DIR", enriched_dir)
        monkeypatch.setattr(dgs, "HF_CACHE", cache)

        out = dgs.load_days(["2026-07-23"])

        assert out["src"].tolist() == ["enriched"]

    def test_uses_cache_when_no_enriched(self, tmp_path, monkeypatch):
        enriched_dir = tmp_path / "no_enriched"
        cache = tmp_path / "cache"
        _write_parquet(
            cache / "quote_history_2026-07-23.parquet",
            [{"src": "cache", "value": 2}],
        )
        monkeypatch.setattr(dgs, "ENRICHED_DIR", enriched_dir)
        monkeypatch.setattr(dgs, "HF_CACHE", cache)

        out = dgs.load_days(["2026-07-23"])

        assert out["src"].tolist() == ["cache"]

    def test_downloads_caches_and_reads_when_neither_exists(
        self, tmp_path, monkeypatch
    ):
        enriched_dir = tmp_path / "enriched"
        cache = tmp_path / "cache"
        source = tmp_path / "source.parquet"
        _write_parquet(source, [{"src": "downloaded", "value": 3}])
        calls = []
        monkeypatch.setitem(sys.modules, "huggingface_hub",
                            _fake_hf(source, calls))
        monkeypatch.setattr(dgs, "ENRICHED_DIR", enriched_dir)
        monkeypatch.setattr(dgs, "HF_CACHE", cache)

        out = dgs.load_days(["2026-07-23"])

        assert out["src"].tolist() == ["downloaded"]
        assert calls == [(
            "papylove/kalshi-15m-data",
            "quote_history/2026-07-23.parquet",
            "dataset",
        )]
        cached = cache / "quote_history_2026-07-23.parquet"
        assert cached.exists()
        assert cached.read_bytes() == source.read_bytes()

    def test_local_cache_is_not_re_downloaded(self, tmp_path, monkeypatch):
        enriched_dir = tmp_path / "no_enriched"
        cache = tmp_path / "cache"
        _write_parquet(
            cache / "quote_history_2026-07-23.parquet",
            [{"src": "cache", "value": 2}],
        )
        calls = []

        def boom(*args, **kwargs):
            calls.append(args)
            raise AssertionError("hf_hub_download must not be called")

        mod = types.ModuleType("huggingface_hub")
        mod.hf_hub_download = boom
        monkeypatch.setitem(sys.modules, "huggingface_hub", mod)
        monkeypatch.setattr(dgs, "ENRICHED_DIR", enriched_dir)
        monkeypatch.setattr(dgs, "HF_CACHE", cache)

        out = dgs.load_days(["2026-07-23"])

        assert out["src"].tolist() == ["cache"]
        assert calls == []

    def test_multiple_days_concatenate_in_order_with_reset_index(
        self, tmp_path, monkeypatch
    ):
        enriched_dir = tmp_path / "enriched"
        cache = tmp_path / "cache"
        _write_parquet(enriched_dir / "quote_history_2026-07-23.enriched.parquet",
                       [{"src": "d1", "v": 1}, {"src": "d1", "v": 2}])
        _write_parquet(enriched_dir / "quote_history_2026-07-24.enriched.parquet",
                       [{"src": "d2", "v": 3}])
        monkeypatch.setattr(dgs, "ENRICHED_DIR", enriched_dir)
        monkeypatch.setattr(dgs, "HF_CACHE", cache)

        out = dgs.load_days(["2026-07-23", "2026-07-24"])

        assert out["src"].tolist() == ["d1", "d1", "d2"]
        assert out["v"].tolist() == [1, 2, 3]
        assert list(out.index) == [0, 1, 2]

    def test_empty_days_raises_value_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dgs, "ENRICHED_DIR", tmp_path / "enriched")
        monkeypatch.setattr(dgs, "HF_CACHE", tmp_path / "cache")

        with pytest.raises(ValueError):
            dgs.load_days([])


# ---------------------------------------------------------------------------
# build_tickers
# ---------------------------------------------------------------------------


class TestBuildTickers:
    def test_rounds_prices_to_cents(self):
        out = dgs.build_tickers(_df(
            _row(minute=1, yes_bid=0.4567, yes_ask=0.5049),
        ))
        book = out["T1"]["book"][1]
        assert book["bid"] == 46
        assert book["ask"] == 50

    def test_volume_prefers_yes_then_no_side(self):
        out = dgs.build_tickers(_df(
            _row(minute=1, yes_vol=0, no_vol=7),
            _row(minute=2, yes_vol=5, no_vol=7),
        ))
        assert out["T1"]["book"][1]["vol"] == 7.0
        assert out["T1"]["book"][1]["yes_vol"] == 0.0
        assert out["T1"]["book"][1]["no_vol"] == 7.0
        assert out["T1"]["book"][2]["vol"] == 5.0

    def test_volume_zero_when_both_sides_zero_ignores_raw_volume(self):
        out = dgs.build_tickers(_df(
            _row(minute=1, yes_vol=0, no_vol=0, volume=999),
        ))
        assert out["T1"]["book"][1]["vol"] == 0.0

    def test_nonfinite_spot_and_sigma_become_zero(self):
        out = dgs.build_tickers(_df(
            _row(minute=1, spot=float("nan"), sigma_per_min=float("inf"),
                 result="yes"),
            _row(minute=2, spot=None, sigma_per_min="garbage", result="yes"),
        ))
        assert out["T1"]["book"][1]["spot"] == 0.0
        assert out["T1"]["book"][1]["sigma_per_min"] == 0.0
        assert out["T1"]["book"][2]["spot"] == 0.0
        assert out["T1"]["book"][2]["sigma_per_min"] == 0.0

    def test_settlement_row_supplies_metadata_and_result(self):
        out = dgs.build_tickers(_df(
            _row(minute=1, floor_strike=100_000.0, result="",
                 yes_bid=0.10, yes_ask=0.20),
            _row(minute=15, floor_strike=100_001.0, result="YES",
                 yes_bid=0.30, yes_ask=0.40),
        ))
        meta = out["T1"]
        assert meta["strike"] == 100_001.0
        assert meta["yes_won"] is True
        assert meta["has_result"] is True
        assert set(meta["book"]) == {1, 15}

    def test_uppercase_result_counts_as_yes(self):
        out = dgs.build_tickers(_df(_row(minute=1, result="YES")))
        assert out["T1"]["yes_won"] is True

    def test_groups_by_ticker_not_series(self):
        out = dgs.build_tickers(_df(
            _row(ticker="T1", minute=1),
            _row(ticker="T2", minute=1),
        ))
        assert set(out) == {"T1", "T2"}
        assert set(out["T1"]["book"]) == {1}
        assert set(out["T2"]["book"]) == {1}
        assert out["T1"]["series"] == "KXBTC15M"
        assert out["T2"]["series"] == "KXBTC15M"

    def test_sorts_rows_by_minute(self):
        out = dgs.build_tickers(_df(
            _row(minute=5, yes_bid=0.55),
            _row(minute=1, yes_bid=0.11),
            _row(minute=3, yes_bid=0.33),
        ))
        assert sorted(out["T1"]["book"]) == [1, 3, 5]
        assert out["T1"]["book"][1]["bid"] == 11
        assert out["T1"]["book"][3]["bid"] == 33
        assert out["T1"]["book"][5]["bid"] == 55

    def test_expiration_zero_when_column_missing(self):
        rows = _row(minute=1)
        rows.pop("expiration_value")
        out = dgs.build_tickers(pd.DataFrame([rows]))
        assert out["T1"]["expiration"] == 0.0

    def test_empty_dataframe_returns_empty_dict(self):
        df = pd.DataFrame(columns=["ticker", "series", "minute", "open_ts",
                                   "close_ts", "floor_strike", "expiration_value",
                                   "yes_bid", "yes_ask", "volume", "spot",
                                   "sigma_per_min", "result"])
        assert dgs.build_tickers(df) == {}


# ---------------------------------------------------------------------------
# load_collected
# ---------------------------------------------------------------------------


class TestLoadCollected:
    def test_reads_jsonl_with_inferred_types(self, tmp_path):
        p = tmp_path / "books.jsonl"
        p.write_text(
            '{"ticker": "T1", "series": "KXBTC15M", "minute": 1, '
            '"open_ts": 1700000000, "close_ts": 1700000900, '
            '"floor_strike": 100000.0, "yes_bid": 0.80, "yes_ask": 0.82, '
            '"yes_vol": 50, "no_vol": 50, "spot": 100.5, '
            '"sigma_per_min": 0.003, "result": "yes"}\n'
            '{"ticker": "T2", "series": "KXETH15M", "minute": 2, '
            '"open_ts": 1700000000, "close_ts": 1700000900, '
            '"floor_strike": 200000.0, "yes_bid": 0.70, "yes_ask": 0.72, '
            '"yes_vol": 30, "no_vol": 30, "spot": 99.5, '
            '"sigma_per_min": 0.002, "result": "no"}\n'
        )

        df = dgs.load_collected(str(p))

        assert len(df) == 2
        assert str(df["minute"].dtype) == "int64"
        assert abs(df["yes_bid"].iloc[0] - 0.80) < 1e-12
        assert abs(df["spot"].iloc[1] - 99.5) < 1e-12
        assert df["ticker"].tolist() == ["T1", "T2"]

    def test_null_spot_becomes_nan_and_build_tickers_zero(self, tmp_path):
        p = tmp_path / "books.jsonl"
        p.write_text(
            '{"ticker": "T1", "series": "KXBTC15M", "minute": 1, '
            '"open_ts": 1700000000, "close_ts": 1700000900, '
            '"floor_strike": 100000.0, "yes_bid": 0.80, "yes_ask": 0.82, '
            '"yes_vol": 50, "no_vol": 50, "spot": null, '
            '"sigma_per_min": 0.003, "result": "yes"}\n'
        )
        df = dgs.load_collected(str(p))
        assert math.isnan(df["spot"].iloc[0])

        out = dgs.build_tickers(df)
        assert out["T1"]["book"][1]["spot"] == 0.0


# ---------------------------------------------------------------------------
# load_index_ticks
# ---------------------------------------------------------------------------


class TestLoadIndexTicks:
    def test_coerces_string_time_and_value(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text(
            '{"asset": "BTC", "time": "2000", "value": "60100.5"}\n'
            '{"asset": "BTC", "time": "1000", "value": "60000"}\n'
        )

        ticks = dgs.load_index_ticks(str(p))

        assert ticks["BTC"] == [(1000, 60000.0), (2000, 60100.5)]
        assert all(isinstance(t, int) for t, _ in ticks["BTC"])
        assert all(isinstance(v, float) for _, v in ticks["BTC"])

    def test_preserves_duplicate_times_and_ignores_extra_keys(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text(
            '{"asset": "BTC", "time": 1000, "value": 1.0, "venue": "x"}\n'
            '{"asset": "BTC", "time": 1000, "value": 2.0, "venue": "y"}\n'
            '{"asset": "BTC", "time": 2000, "value": 3.0}\n'
        )

        ticks = dgs.load_index_ticks(str(p))

        assert ticks["BTC"] == [(1000, 1.0), (1000, 2.0), (2000, 3.0)]

    def test_malformed_json_line_raises(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text('{"asset": "BTC", "time": 1000, "value": 1.0}\nnot json\n')

        with pytest.raises(json.JSONDecodeError):
            dgs.load_index_ticks(str(p))


# ---------------------------------------------------------------------------
# index_spot_at
# ---------------------------------------------------------------------------


class TestIndexSpotAt:
    def test_tie_returns_last_tick_at_same_ms(self):
        ticks = {"BTC": [(1000, 1.0), (1000, 2.0), (2000, 3.0)]}
        assert dgs.index_spot_at(ticks, "BTC", 1) == 2.0

    def test_after_last_tick_returns_last(self):
        ticks = {"BTC": [(1000, 1.0), (2000, 3.0)]}
        assert dgs.index_spot_at(ticks, "BTC", 99) == 3.0

    def test_single_tick_at_epoch_zero(self):
        assert dgs.index_spot_at({"BTC": [(0, 42.0)]}, "BTC", 0) == 42.0

    def test_one_millisecond_before_first_is_none(self):
        ticks = {"BTC": [(1000, 1.0)]}
        assert dgs.index_spot_at(ticks, "BTC", 0) is None


# ---------------------------------------------------------------------------
# repriced_against_index
# ---------------------------------------------------------------------------


class TestRepricedAgainstIndex:
    def test_reprices_sol_and_keeps_uncovered_assets(self):
        df = _df(
            {"series": "KXSOL15M", "open_ts": 1000, "minute": 1, "spot": 999.0},
            {"series": "KXBTC15M", "open_ts": 2000, "minute": 1, "spot": 111.0},
        )
        ticks = {"SOL": [(1_060_000, 55.5)]}  # minute 2 would be 1060s; minute 1 is 1000s

        # The SOL row is minute 1 -> ts 1000s, so add a tick at that instant.
        ticks["SOL"] = [(1_000_000, 55.5)]
        result, matched, total = dgs.repriced_against_index(df, ticks)

        assert total == 2
        assert matched == 1
        assert result.iloc[0]["spot"] == 55.5
        assert result.iloc[1]["spot"] == 111.0  # BTC has no coverage

    def test_minute_string_and_float_open_ts_are_int_coerced(self):
        df = _df(
            {"series": "KXBTC15M", "open_ts": 1000.0, "minute": "2",
             "spot": 999.0},
        )
        ticks = {"BTC": [(1_060_000, 77.7)]}

        result, matched, total = dgs.repriced_against_index(df, ticks)

        assert matched == 1
        assert total == 1
        assert result.iloc[0]["spot"] == 77.7

    def test_zero_spot_with_coverage_is_replaced(self):
        df = _df({"series": "KXBTC15M", "open_ts": 1000, "minute": 1,
                  "spot": 0})
        ticks = {"BTC": [(1_000_000, 42.42)]}

        result, matched, _ = dgs.repriced_against_index(df, ticks)

        assert matched == 1
        assert result.iloc[0]["spot"] == 42.42

    def test_matched_counts_rows_not_tickers(self):
        df = _df(
            {"series": "KXBTC15M", "open_ts": 1000, "minute": 1, "spot": 1.0},
            {"series": "KXBTC15M", "open_ts": 1000, "minute": 2, "spot": 2.0},
        )
        ticks = {"BTC": [(1_000_000, 10.0), (1_060_000, 20.0)]}

        result, matched, total = dgs.repriced_against_index(df, ticks)

        assert (matched, total) == (2, 2)
        assert result["spot"].tolist() == [10.0, 20.0]

    def test_returns_copy_and_preserves_input_index(self):
        df = pd.DataFrame(
            [{"series": "KXBTC15M", "open_ts": 1000, "minute": 1, "spot": 1.0},
             {"series": "KXBTC15M", "open_ts": 1000, "minute": 2, "spot": 2.0}],
            index=[10, 20],
        )
        original = df["spot"].tolist()
        ticks = {"BTC": [(1_000_000, 10.0), (1_060_000, 20.0)]}

        result, matched, total = dgs.repriced_against_index(df, ticks)

        assert matched == 2 and total == 2
        assert df["spot"].tolist() == original
        assert list(result.index) == [10, 20]
        assert result["spot"].tolist() == [10.0, 20.0]

    def test_mixed_coverage_counts_and_keeps_feed(self):
        df = _df(
            {"series": "KXBTC15M", "open_ts": 1000, "minute": 1, "spot": 1.0},
            {"series": "KXBTC15M", "open_ts": 1000, "minute": 2, "spot": 2.0},
            {"series": "KXETH15M", "open_ts": 2000, "minute": 1, "spot": 3.0},
        )
        ticks = {"BTC": [(1_000_000, 10.0), (1_060_000, 20.0)]}

        result, matched, total = dgs.repriced_against_index(df, ticks)

        assert (matched, total) == (2, 3)
        assert result["spot"].tolist() == [10.0, 20.0, 3.0]