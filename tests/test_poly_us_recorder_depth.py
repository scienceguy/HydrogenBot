"""Polymarket US must record the full ladder it receives, on its own clock.

Defect being pinned: the recorder passed levels=3 (the venue sends every level)
and its snapshot cadence was the 60s discover sleep, so book_continuous.jsonl
held a top-3 ladder roughly once a minute - neither full depth nor seamless.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import poly_us_recorder as MOD  # noqa: E402
import poly_us_stream  # noqa: E402


class FakeBBO:
    yes_bid = 0.05
    yes_ask = 0.06


class FakeStream:
    def __init__(self, n_levels=100):
        self.n_levels = n_levels
        self.levels_requested = []

    def get_bbo(self, slug):
        return FakeBBO()

    def get_orderbook_depth(self, slug, levels=None):
        self.levels_requested.append(levels)
        return {
            "slug": slug,
            "yes_bids": [[0.05 - 0.01 * i, 10.0 + i]
                         for i in range(self.n_levels)],
            "yes_asks": [[0.06 + 0.01 * i, 20.0 + i]
                         for i in range(self.n_levels)],
        }


def test_every_level_the_venue_sent_is_written(tmp_path, monkeypatch):
    book = tmp_path / "book.jsonl"
    monkeypatch.setattr(MOD, "BOOK_LOG", str(book))
    monkeypatch.setattr(MOD, "BOOK_LEVELS", 0)
    monkeypatch.setattr(MOD, "SNAPSHOT_INTERVAL_S", 5.0)
    stream = FakeStream(n_levels=100)
    n = MOD.write_snapshot(stream, ["S"], {})
    assert n == 1
    row = json.loads(book.read_text().strip())
    assert len(row["ladder"]["yes_bids"]) == 100
    assert len(row["ladder"]["yes_asks"]) == 100
    # 0 means "all": the request must not be a small truncation
    assert stream.levels_requested[0] >= 1000


def test_a_configured_depth_is_honoured(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "BOOK_LOG", str(tmp_path / "b.jsonl"))
    monkeypatch.setattr(MOD, "BOOK_LEVELS", 20)
    stream = FakeStream(n_levels=100)
    MOD.write_snapshot(stream, ["S"], {})
    assert stream.levels_requested[0] == 20


def test_the_snapshot_interval_prevents_duplicate_rows(tmp_path, monkeypatch):
    book = tmp_path / "b.jsonl"
    monkeypatch.setattr(MOD, "BOOK_LOG", str(book))
    monkeypatch.setattr(MOD, "BOOK_LEVELS", 0)
    last = {}
    stream = FakeStream(n_levels=3)
    assert MOD.write_snapshot(stream, ["S"], last) == 1
    assert MOD.write_snapshot(stream, ["S"], last) == 0
    assert len(book.read_text().strip().splitlines()) == 1


def test_gap_fields_is_loud_about_a_stale_book():
    line = MOD.gap_fields({"a": 100.0}, ["a", "b"], 130.0, 5.0)
    # b has never snapshotted: that is "missing", not a 56-year-old book
    assert "snaps_missing=1" in line
    assert "snaps_stale=1" in line
    assert "max_snap_age_s=30.0" in line


def _reset_delta(monkeypatch, path):
    monkeypatch.setattr(MOD, "DELTA_LOG", str(path))
    monkeypatch.setattr(MOD, "_delta_fp", None)
    monkeypatch.setattr(MOD, "_delta_sig", {})
    monkeypatch.setattr(MOD, "_delta_bytes", 0)
    monkeypatch.setattr(MOD, "_deltas_written", 0)
    monkeypatch.setattr(MOD, "_delta_errors", 0)


def test_every_changed_book_push_is_one_row(tmp_path, monkeypatch):
    path = tmp_path / "deltas.jsonl"
    _reset_delta(monkeypatch, path)
    assert MOD.write_book_delta("S", [[0.05, 5.0]], [[0.06, 7.0]]) == 1
    # an identical push carries no delta
    assert MOD.write_book_delta("S", [[0.05, 5.0]], [[0.06, 7.0]]) == 0
    # a size change is a delta
    assert MOD.write_book_delta("S", [[0.05, 4.0]], [[0.06, 7.0]]) == 1
    rows = [json.loads(l) for l in path.read_text().splitlines()]
    assert len(rows) == 2
    assert rows[1]["yes_bids"] == [[0.05, 4.0]]
    if MOD._delta_fp is not None:
        MOD._delta_fp.close()
        MOD._delta_fp = None


def test_the_websocket_handler_itself_writes_the_delta(monkeypatch, tmp_path):
    """The delta must be written by the handler, not by a poll: a poll is
    exactly what lost the sub-second changes."""
    _reset_delta(monkeypatch, tmp_path / "d.jsonl")
    monkeypatch.setattr(MOD.poly_us_stream.PolyStream, "_on_market_data",
                        lambda self, m: None)

    class Lvl:
        def __init__(self, p, s):
            self.price, self.size = p, s

    ob = type("OB", (), {"yes_bids": [Lvl(0.05, 5.0)],
                         "yes_asks": [Lvl(0.06, 7.0)]})()
    obj = object.__new__(MOD.RecordingStream)
    import threading
    obj._orderbook_lock = threading.Lock()
    obj._orderbook = {"S": ob}
    MOD.RecordingStream._on_market_data(
        obj, {"marketData": {"marketSlug": "S"}})
    assert MOD._deltas_written == 1
    if MOD._delta_fp is not None:
        MOD._delta_fp.close()
        MOD._delta_fp = None


def test_clock_slugs_reproduce_a_recorded_window_without_rest():
    """The 15m updown slugs are deterministic: at 22:17Z the tape holds
    2026-12-03-2215z and the next window is 2230z, so the active family needs
    no REST call (REST polling is where the 429s came from)."""
    import calendar
    import time as _t
    e = calendar.timegm(_t.strptime("2026-12-03 22:17:00", "%Y-%m-%d %H:%M:%S"))
    slugs = MOD.clock_slugs(e)
    assert "cpc-btc-updown-15m-2026-12-03-2215z" in slugs
    assert "cpcsol-sol-updown-15m-2026-12-03-2230z" in slugs
    assert len(slugs) == 8  # four coins x (current + next window)


def test_rest_call_counter_reports_the_measured_rate():
    """Discovery is allowed; DDoSing is not. The counter must show the calls
    made in the last 60s so the rate is evidence, not an assumption."""
    import time as _t
    MOD._rest_times[:] = []
    MOD.note_rest()
    MOD.note_rest()
    assert len(MOD._rest_times) == 2
    MOD._rest_times[:] = [_t.time() - 120]
    MOD.note_rest()
    assert len(MOD._rest_times) == 1  # the old call is outside the window


def test_a_never_snapshotted_slug_is_missing_not_ancient():
    """A tracked slug with no snapshot yet reported max_snap_age_s equal to
    the epoch (56 years) live on 2026-12-05. Missing is loud and honest."""
    line = MOD.gap_fields({"a": 100.0}, ["a", "b"], 130.0, 5.0)
    assert "snaps_missing=1" in line
    assert "snaps_stale=1" in line  # a is 30s old, > 3*5s
    assert "179" not in line


# --- Reconnect REST re-sync: no sequence numbers, no gap detection ---
# The market channel carries no sequence number and no gap detection, so a
# websocket disconnect silently loses updates. The only safe recovery is a
# REST /book re-fetch for every tracked slug BEFORE resubscribing, applied
# as a full replacement of that slug's book state, with the hole reported
# as a gap rather than filled with a fabricated row.

def test_a_reconnect_refetches_the_rest_book_once_per_tracked_slug(
        tmp_path, monkeypatch, capsys):
    fetched = []

    def fake_fetch(slug):
        # fetch_book unwraps the gateway envelope, so this is the marketData
        fetched.append(slug)
        return {
            "marketSlug": slug,
            "bids": [{"px": {"value": "0.55"}, "qty": "10"},
                     {"px": {"value": "0.54"}, "qty": "20"}],
            "offers": [{"px": {"value": "0.58"}, "qty": "5"}],
        }

    monkeypatch.setattr(MOD, "fetch_book", fake_fetch)
    stream = poly_us_stream.PolyStream(key_id="", secret_key="")
    # a pre-hole book that must be REPLACED, not merged with the REST one
    MOD.apply_book(stream, "s1", {"bids": [{"px": {"value": "0.01"},
                                           "qty": "1"}],
                                  "offers": []})

    n = MOD.resync_book(stream, ["s1", "s2"])

    assert n == 2
    # exactly one /book request per tracked slug: a second call per slug
    # doubles the REST cost of every reconnect for no new evidence
    assert sorted(fetched) == ["s1", "s2"]
    assert fetched.count("s1") == 1 and fetched.count("s2") == 1
    # applied as a FULL replacement of the slug's recorded book state
    bbo = stream.get_bbo("s1")
    assert bbo is not None and bbo.yes_bid == 0.55 and bbo.yes_ask == 0.58
    ob = stream.get_orderbook("s1")
    assert [lvl.price for lvl in ob.yes_bids] == [0.55, 0.54]  # sorted desc
    assert [lvl.price for lvl in ob.yes_asks] == [0.58]
    # the stale pre-hole level is gone, not merged into the REST snapshot
    assert 0.01 not in [lvl.price for lvl in ob.yes_bids]
    out = capsys.readouterr().out
    assert "REST_SYNC slugs=2 rest_ms=" in out


def test_a_reconnect_writes_no_book_row_for_the_hole_window(
        tmp_path, monkeypatch):
    """The hole is a recorded gap, never an interpolation: the re-sync
    replaces the cached state only, so no row is written with a timestamp
    we invented for a window we were not connected for."""
    book_log = tmp_path / "book.jsonl"
    delta_log = tmp_path / "deltas.jsonl"
    monkeypatch.setattr(MOD, "BOOK_LOG", str(book_log))
    monkeypatch.setattr(MOD, "DELTA_LOG", str(delta_log))
    monkeypatch.setattr(
        MOD, "fetch_book",
        lambda slug: {"marketSlug": slug,
                      "bids": [{"px": {"value": "0.55"}, "qty": "10"}],
                      "offers": [{"px": {"value": "0.58"}, "qty": "5"}]})
    stream = poly_us_stream.PolyStream(key_id="", secret_key="")
    MOD.resync_book(stream, ["s1", "s2"])
    # no fabricated row in either evidence-plane file
    assert not book_log.exists()
    assert not delta_log.exists()
    # and the only time the re-sync leaves behind is a measured receive time
    assert stream.get_orderbook("s1").updated_at > 0


def test_gap_fields_reports_the_restart_window(monkeypatch):
    """The reconnect duration belongs in the heartbeat's gap signal, beside
    snaps_missing vs snaps_stale: a lost hole must be measurable after the
    fact, not inferred from a short file."""
    line = MOD.gap_fields({"a": time.time()}, ["a"], time.time(), 5.0)
    assert "restart_ms=" in line
    monkeypatch.setattr(MOD, "_last_restart_ms", 4321)
    assert "restart_ms=4321" in MOD.gap_fields(
        {"a": time.time()}, ["a"], time.time(), 5.0)
