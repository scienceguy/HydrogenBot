"""Trade-record markout schema tests (recorded fixtures, no network).

The trade writer attaches the last logged top-of-book mid (mid_fill) and that
row's timestamp (orderbook_ts) so 1s/3s/10s post-fill markouts are computable
from the recorder's own output. The keys are attached only from a book row
logged at or before the fill and no older than MARKOUT_BOOK_MAX_AGE_MS; when
no such row exists the keys are omitted - a missing measurement is missing,
never null and never zero.
"""
import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "kalshi_depth_recorder.py"

SPEC = importlib.util.spec_from_file_location("kalshi_depth_recorder_trade_markout_ut", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)

TICKER = "KXBTC15M-26DEC041200-00"
SNAP = {
    "market_ticker": TICKER,
    "yes_dollars_fp": [["0.6000", "300.00"], ["0.5800", "120.00"]],
    "no_dollars_fp": [["0.3900", "80.00"], ["0.4100", "40.00"]],
}
TRADE = {
    "market_ticker": TICKER,
    "ts_ms": 1764840005000,
    "yes_price_dollars": "0.5950",
    "count_fp": "10.00",
    "taker_side": "yes",
}


def _recorder(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    rec = MOD.Recorder()
    rec.apply_snapshot(SNAP)
    return rec


def _rows(tmp_path, kind):
    path = tmp_path / ("%s_kxbtc15m.jsonl" % kind)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_trade_carries_mid_and_orderbook_ts_from_fresh_book(tmp_path, monkeypatch):
    """Guards against: markout fields missing from a trade whose book state
    is recorded, which was the stated blocker of 1s/3s/10s markouts."""
    rec = _recorder(tmp_path, monkeypatch)
    rec.log_book(TICKER, 1764840002000)
    rec.log_trade(dict(TRADE), 1764840005000)
    trade = _rows(tmp_path, "trade")[-1]
    assert trade["orderbook_ts"] == 1764840002000
    # best yes bid 60c; no bids 41c/39c map to asks 59c/61c, best ask 59c
    assert trade["mid_fill"] == 0.595


def test_trade_without_any_book_row_omits_markout_keys(tmp_path, monkeypatch):
    """Guards against: a null or zero mid attached to a fill with no recorded
    book, which would fabricate a markout input."""
    rec = _recorder(tmp_path, monkeypatch)
    rec.log_trade(dict(TRADE), 1764840005000)
    trade = _rows(tmp_path, "trade")[-1]
    assert "mid_fill" not in trade
    assert "orderbook_ts" not in trade


def test_trade_older_than_book_age_bound_omits_markout_keys(tmp_path, monkeypatch):
    """Guards against: a stale mid attached to a much later fill."""
    rec = _recorder(tmp_path, monkeypatch)
    rec.log_book(TICKER, 1764840002000)
    rec.log_trade(dict(TRADE), 1764840002000 + MOD.MARKOUT_BOOK_MAX_AGE_MS + 1)
    trade = _rows(tmp_path, "trade")[-1]
    assert "mid_fill" not in trade and "orderbook_ts" not in trade


def test_trade_boundary_age_attaches_markout_keys(tmp_path, monkeypatch):
    """Guards against: off-by-one at the age bound dropping a usable mid."""
    rec = _recorder(tmp_path, monkeypatch)
    rec.log_book(TICKER, 1764840002000)
    rec.log_trade(dict(TRADE), 1764840002000 + MOD.MARKOUT_BOOK_MAX_AGE_MS)
    trade = _rows(tmp_path, "trade")[-1]
    assert trade["orderbook_ts"] == 1764840002000
    assert trade["mid_fill"] == 0.595


def test_existing_trade_fields_unchanged(tmp_path, monkeypatch):
    """Guards against: the schema addition altering any pre-existing field."""
    rec = _recorder(tmp_path, monkeypatch)
    rec.log_book(TICKER, 1764840002000)
    rec.log_trade(dict(TRADE), 1764840005000)
    trade = _rows(tmp_path, "trade")[-1]
    assert trade["ts"] == 1764840005000
    assert trade["recv_ts"] == 1764840005000
    assert trade["ticker"] == TICKER
    assert trade["price"] == 60  # existing int-cent semantics: round(59.5) -> 60
    assert trade["size"] == 10.0  # count_fp fixed-point: 10.00 -> 10 contracts
    assert trade["side"] == "yes"
    assert "raw" in trade