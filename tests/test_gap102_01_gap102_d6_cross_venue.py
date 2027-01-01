#!/usr/bin/env python3
"""GAP102-01: unit tests for tools/edge_search/d6_cross_venue.py loaders.

Focus: load_poly_books_for_slug and load_poly_trades_for_slug (the two public
symbols no existing test references). Both read their module-level tape path,
so each test monkeypatches it to a tmp_path jsonl fixture and exercises:
slug filtering, inclusive time window, epoch-seconds vs epoch-milliseconds
detection, malformed/blank lines, missing fields, sorting, empty/missing files.

DRY-only, pure fixtures, no network/keys/services. ASCII, compile-clean.
"""

import importlib.util
import json
import pathlib

import pytest


_SCRIPT = (pathlib.Path(__file__).resolve().parents[1] / "tools" / "edge_search"
           / "d6_cross_venue.py")


def _load():
    spec = importlib.util.spec_from_file_location(
        "d6_cross_venue_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def m():
    return _load()


SLUG = "btc-up-down-15m-26dec30-0600z"
OTHER = "eth-up-down-15m-26dec30-0600z"
T0 = 1_767_225_500_000
T1 = 1_767_225_700_000


def s(ms):
    """ms -> epoch seconds float."""
    return ms / 1000.0


def _book_row(ts, bid=0.40, ask=0.44, slug=SLUG):
    return {"slug": slug, "ts": ts, "bestBid": bid, "bestAsk": ask}


def _trade_row(ts, price=0.50, side="yes", slug=SLUG):
    return {"slug": slug, "recv_ts": ts, "price": price, "taker_side": side}


def _write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(path)


def _write_text(path, text):
    path.write_text(text)
    return str(path)


# --- load_poly_books_for_slug ----------------------------------------------


def test_books_matching_slug_window_sorted_and_types(m, tmp_path, monkeypatch):
    rows = [
        _book_row(s(T0) - 5, 0.10, 0.20),                 # before window
        _book_row(s(T0), 0.40, 0.44),                     # exact t0
        _book_row(s(T0 + 1000), 0.41, 0.45),
        _book_row(s(T1), 0.42, 0.46),                     # exact t1
        _book_row(s(T1 + 1000), 0.43, 0.47),              # after window
        _book_row(s(T0 + 2000), 0.90, 0.95, OTHER),        # other slug
    ]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    out = m.load_poly_books_for_slug(SLUG, T0, T1)
    assert out == [(T0, 0.40, 0.44), (T0 + 1000, 0.41, 0.45), (T1, 0.42, 0.46)]
    assert all(isinstance(r, tuple) and len(r) == 3 for r in out)
    assert all(isinstance(r[0], int) for r in out)
    assert all(isinstance(r[1], float) and isinstance(r[2], float) for r in out)


def test_books_epoch_milliseconds_passed_through(m, tmp_path, monkeypatch):
    rows = [
        _book_row(T0 + 5000, 0.50, 0.60),                 # already ms
        _book_row(s(T0), 0.70, 0.80),                     # seconds
    ]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    out = m.load_poly_books_for_slug(SLUG, T0, T0 + 10000)
    assert out == [(T0, 0.70, 0.80), (T0 + 5000, 0.50, 0.60)]


def test_books_exactly_1e12_is_milliseconds(m, tmp_path, monkeypatch):
    # the seconds/ms branch is `ts < 1e12`, so exactly 1e12 takes the ms branch
    rows = [_book_row(10 ** 12, 0.25, 0.75)]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    assert m.load_poly_books_for_slug(SLUG, 10 ** 12, 10 ** 12) == [
        (10 ** 12, 0.25, 0.75)]


def test_books_missing_or_null_ts_skipped(m, tmp_path, monkeypatch):
    rows = [
        {"slug": SLUG, "bestBid": 0.4, "bestAsk": 0.5},
        {"slug": SLUG, "ts": None, "bestBid": 0.4, "bestAsk": 0.5},
        _book_row(s(T0 + 100), 0.3, 0.6),
    ]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == [(T0 + 100, 0.3, 0.6)]


def test_books_missing_bid_or_ask_skipped(m, tmp_path, monkeypatch):
    rows = [
        {"slug": SLUG, "ts": s(T0 + 100), "bestAsk": 0.5},            # no bid
        {"slug": SLUG, "ts": s(T0 + 200), "bestBid": 0.4},            # no ask
        {"slug": SLUG, "ts": s(T0 + 300)},                            # neither
        _book_row(s(T0 + 400), 0.2, 0.8),
    ]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == [(T0 + 400, 0.2, 0.8)]


def test_books_zero_prices_are_kept(m, tmp_path, monkeypatch):
    # 0.0 is a valid float, not a missing field
    rows = [_book_row(s(T0 + 100), 0.0, 0.0)]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == [(T0 + 100, 0.0, 0.0)]


def test_books_numeric_string_prices_accepted(m, tmp_path, monkeypatch):
    rows = [_book_row(s(T0 + 100), "0.40", "0.44")]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == [(T0 + 100, 0.40, 0.44)]


def test_books_null_slug_not_matched(m, tmp_path, monkeypatch):
    rows = [{"slug": None, "ts": s(T0 + 100), "bestBid": 0.4, "bestAsk": 0.5},
            _book_row(s(T0 + 200), 0.3, 0.6)]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == [(T0 + 200, 0.3, 0.6)]


def test_books_malformed_and_blank_lines_skipped(m, tmp_path, monkeypatch):
    path = tmp_path / "books.jsonl"
    path.write_text(
        '{"slug": "BROKEN", "ts": }\n\n   \n'
        + json.dumps(_book_row(s(T0 + 100), 0.3, 0.6)) + "\n"
        + "not json at all\n")
    monkeypatch.setattr(m, "POLY_BOOK_FILE", str(path))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == [(T0 + 100, 0.3, 0.6)]


def test_books_empty_file_returns_empty(m, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "POLY_BOOK_FILE", _write_text(tmp_path / "b.jsonl", ""))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == []


def test_books_blank_only_file_returns_empty(m, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "POLY_BOOK_FILE", _write_text(tmp_path / "b.jsonl", "\n\n  \n"))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == []


def test_books_missing_file_raises(m, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "POLY_BOOK_FILE", str(tmp_path / "nope.jsonl"))
    with pytest.raises(FileNotFoundError):
        m.load_poly_books_for_slug(SLUG, T0, T1)


def test_books_inverted_window_returns_empty(m, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl",
                                     [_book_row(s(T0 + 100))]))
    assert m.load_poly_books_for_slug(SLUG, T1, T0) == []


def test_books_no_rows_in_window_returns_empty(m, tmp_path, monkeypatch):
    rows = [_book_row(s(T0) - 10000), _book_row(s(T1) + 10000)]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == []


def test_books_duplicate_timestamps_keep_file_order(m, tmp_path, monkeypatch):
    rows = [_book_row(s(T0 + 100), 0.40, 0.44),
            _book_row(s(T0 + 100), 0.41, 0.45)]
    monkeypatch.setattr(m, "POLY_BOOK_FILE",
                        _write_jsonl(tmp_path / "books.jsonl", rows))
    assert m.load_poly_books_for_slug(SLUG, T0, T1) == [
        (T0 + 100, 0.40, 0.44), (T0 + 100, 0.41, 0.45)]


# --- load_poly_trades_for_slug ----------------------------------------------


def test_trades_matching_slug_window_sorted_and_types(m, tmp_path, monkeypatch):
    rows = [
        _trade_row(s(T0) - 5, 0.10, "no"),                 # before
        _trade_row(s(T0), 0.50, "yes"),                    # exact t0
        _trade_row(s(T0 + 1000), 0.55, "no"),
        _trade_row(s(T1), 0.60, "yes"),                    # exact t1
        _trade_row(s(T1 + 1000), 0.70, "yes"),             # after
        _trade_row(s(T0 + 2000), 0.99, "yes", OTHER),      # other slug
    ]
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl", rows))
    out = m.load_poly_trades_for_slug(SLUG, T0, T1)
    assert out == [(T0, 0.50, "yes"), (T0 + 1000, 0.55, "no"), (T1, 0.60, "yes")]
    assert all(isinstance(r, tuple) and len(r) == 3 for r in out)
    assert all(isinstance(r[0], int) for r in out)
    assert all(isinstance(r[1], float) for r in out)
    assert all(isinstance(r[2], str) for r in out)


def test_trades_epoch_milliseconds_passed_through(m, tmp_path, monkeypatch):
    rows = [
        _trade_row(T0 + 7000, 0.50, "yes"),                # already ms
        _trade_row(s(T0 + 100), 0.60, "no"),               # seconds
    ]
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl", rows))
    assert m.load_poly_trades_for_slug(SLUG, T0, T0 + 10000) == [
        (T0 + 100, 0.60, "no"), (T0 + 7000, 0.50, "yes")]


def test_trades_exactly_1e12_is_milliseconds(m, tmp_path, monkeypatch):
    rows = [_trade_row(10 ** 12, 0.42, "no")]
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl", rows))
    assert m.load_poly_trades_for_slug(SLUG, 10 ** 12, 10 ** 12) == [
        (10 ** 12, 0.42, "no")]


def test_trades_missing_or_null_recv_ts_skipped(m, tmp_path, monkeypatch):
    rows = [
        {"slug": SLUG, "price": 0.5, "taker_side": "yes"},
        {"slug": SLUG, "recv_ts": None, "price": 0.5, "taker_side": "yes"},
        _trade_row(s(T0 + 100), 0.55, "yes"),
    ]
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl", rows))
    assert m.load_poly_trades_for_slug(SLUG, T0, T1) == [(T0 + 100, 0.55, "yes")]


def test_trades_missing_price_or_side_skipped(m, tmp_path, monkeypatch):
    rows = [
        {"slug": SLUG, "recv_ts": s(T0 + 100), "taker_side": "yes"},   # no price
        {"slug": SLUG, "recv_ts": s(T0 + 200), "price": 0.5},          # no side
        {"slug": SLUG, "recv_ts": s(T0 + 300)},                         # neither
        _trade_row(s(T0 + 400), 0.55, "yes"),
    ]
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl", rows))
    assert m.load_poly_trades_for_slug(SLUG, T0, T1) == [(T0 + 400, 0.55, "yes")]


def test_trades_null_slug_not_matched(m, tmp_path, monkeypatch):
    rows = [{"slug": None, "recv_ts": s(T0 + 100), "price": 0.5, "taker_side": "yes"},
            _trade_row(s(T0 + 200), 0.55, "yes")]
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl", rows))
    assert m.load_poly_trades_for_slug(SLUG, T0, T1) == [(T0 + 200, 0.55, "yes")]


def test_trades_numeric_string_price_accepted(m, tmp_path, monkeypatch):
    rows = [_trade_row(s(T0 + 100), "0.62", "no")]
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl", rows))
    assert m.load_poly_trades_for_slug(SLUG, T0, T1) == [(T0 + 100, 0.62, "no")]


def test_trades_malformed_and_blank_lines_skipped(m, tmp_path, monkeypatch):
    path = tmp_path / "trades.jsonl"
    path.write_text(
        '{"slug": "BROKEN", "recv_ts": }\n\n  \n'
        + json.dumps(_trade_row(s(T0 + 100), 0.55, "yes")) + "\n"
        + "not json\n")
    monkeypatch.setattr(m, "POLY_TRADE_FILE", str(path))
    assert m.load_poly_trades_for_slug(SLUG, T0, T1) == [(T0 + 100, 0.55, "yes")]


def test_trades_empty_file_returns_empty(m, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "POLY_TRADE_FILE", _write_text(tmp_path / "t.jsonl", ""))
    assert m.load_poly_trades_for_slug(SLUG, T0, T1) == []


def test_trades_blank_only_file_returns_empty(m, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "POLY_TRADE_FILE", _write_text(tmp_path / "t.jsonl", "\n\n"))
    assert m.load_poly_trades_for_slug(SLUG, T0, T1) == []


def test_trades_missing_file_raises(m, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "POLY_TRADE_FILE", str(tmp_path / "nope.jsonl"))
    with pytest.raises(FileNotFoundError):
        m.load_poly_trades_for_slug(SLUG, T0, T1)


def test_trades_inverted_window_returns_empty(m, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl",
                                     [_trade_row(s(T0 + 100))]))
    assert m.load_poly_trades_for_slug(SLUG, T1, T0) == []


def test_trades_no_rows_in_window_returns_empty(m, tmp_path, monkeypatch):
    rows = [_trade_row(s(T0) - 10000), _trade_row(s(T1) + 10000)]
    monkeypatch.setattr(m, "POLY_TRADE_FILE",
                        _write_jsonl(tmp_path / "trades.jsonl", rows))
    assert m.load_poly_trades_for_slug(SLUG, T0, T1) == []


# --- both loaders read their own tape ---------------------------------------


def test_books_and_trades_read_their_own_files(m, tmp_path, monkeypatch):
    monkeypatch.setattr(
        m, "POLY_BOOK_FILE",
        _write_jsonl(tmp_path / "books.jsonl",
                     [_book_row(s(T0 + 100), 0.31, 0.33),
                      _book_row(s(T0 + 200), 0.35, 0.37)]))
    monkeypatch.setattr(
        m, "POLY_TRADE_FILE",
        _write_jsonl(tmp_path / "trades.jsonl",
                     [_trade_row(s(T0 + 300), 0.99, "no")]))
    books = m.load_poly_books_for_slug(SLUG, T0, T1)
    trades = m.load_poly_trades_for_slug(SLUG, T0, T1)
    assert books == [(T0 + 100, 0.31, 0.33), (T0 + 200, 0.35, 0.37)]
    assert trades == [(T0 + 300, 0.99, "no")]
    # a books result never carries a trade side and vice versa
    assert all(len(r) == 3 and isinstance(r[2], float) for r in books)
    assert all(len(r) == 3 and isinstance(r[2], str) for r in trades)
