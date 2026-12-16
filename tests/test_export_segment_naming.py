"""The export's segment naming + the zero-segments loud failure (2026-12-04).

Delta's audit found the export matched only an "l2_" prefix that no recorder
emits (kalshi_depth_recorder writes book_/trade_<series>.jsonl;
poly_us_recorder writes book_continuous.jsonl / tape_continuous_trades.jsonl),
so scheduled runs archived NOTHING while exiting 0. These tests pin the real
names, the scratch exclusion, the zero-segments exit-3, and the alert-dedup
window that let one alert suppress every repeat.
"""
import importlib.util
import json
import os
import sqlite3
import time
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "l2_terabox_export_naming", REPO / "scripts" / "l2_terabox_export.py")
l2 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(l2)

FIXED_TS = 1764883200  # pinned mtime; the expected date is DERIVED
DATE = time.strftime("%Y-%m-%d", time.gmtime(FIXED_TS))


def _mk(path, rows=3):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for i in range(rows):
            f.write(json.dumps({"ts": 1000 + i, "type": "l2"}) + "\n")
    os.utime(path, (FIXED_TS, FIXED_TS))
    return path


def test_recorder_names_map_to_the_guide_layout(tmp_path):
    b = _mk(tmp_path / "kalshi_depth" / "book_kxbtc15m.jsonl")
    assert l2.segment_series("book_kxbtc15m.jsonl") == "KXBTC15M"
    assert l2.remote_path_for(str(b)) == \
        "l2_data/kalshi/KXBTC15M/%s/book_kxbtc15m.zst" % DATE
    t = _mk(tmp_path / "kalshi_depth" / "trade_kxeth15m.jsonl")
    assert l2.segment_series("trade_kxeth15m.jsonl") == "KXETH15M"
    assert l2.remote_path_for(str(t)) == \
        "l2_data/kalshi/KXETH15M/%s/trade_kxeth15m.zst" % DATE
    p = _mk(tmp_path / "poly_us" / "book_continuous.jsonl")
    assert l2.remote_path_for(str(p)) == \
        "l2_data/polymarket_us/CONTINUOUS/%s/book_continuous.zst" % DATE
    q = _mk(tmp_path / "poly_us" / "tape_continuous_trades.jsonl")
    assert l2.segment_series("tape_continuous_trades.jsonl") == \
        "CONTINUOUS_TRADES"
    # l2_ stays accepted (backfill/compat)
    l = _mk(tmp_path / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    assert l2.segment_series("l2_kxbtc15m.jsonl") == "KXBTC15M"


def test_scratch_and_archives_are_not_segments(tmp_path):
    """Scratch is excluded; a ROLL GENERATION is the opposite of archive
    scratch: since the 2026-12-05 roll-only directive "<seg>.jsonl.<gen>.zst"
    is the export's only shippable object, so it now classifies and the test
    asserts the name that is still genuinely scratch (a pre-convention
    .pre_intfix archive) is not."""
    for name in ("alpha2_kalshi.jsonl", "recorder.log", "notes.txt",
                 "2026-12-02.jsonl", "book_kxbtc15m.jsonl.pre_intfix.zst"):
        assert l2.segment_series(name) is None, name
    # the shippable roll generation
    assert l2.segment_series("book_kxbtc15m.jsonl.1.zst") == "KXBTC15M"


def test_zero_segments_is_loud_exit_3(tmp_path, monkeypatch, capsys):
    # discover() binds its default root at def time (see the suite's wired
    # fixture note), so replace the function itself for this branch: the test
    # targets the NO_SEGMENTS guard, not the walk.
    monkeypatch.setattr(l2, "discover", lambda root=None: [])
    # NO_SEGMENTS_MATCHED requires .zst files to exist but not match;
    # any_zst_under_tree() checks the real filesystem, so we must also
    # monkeypatch it to return True for this test case.
    monkeypatch.setattr(l2, "any_zst_under_tree", lambda root=None: True)
    rc = l2.main([])
    out = capsys.readouterr().out
    assert rc == 3
    assert "NO_SEGMENTS" in out and json.loads(out)["alert"] is True


def _fresh_db(tmp_path):
    sys.path.insert(0, str(REPO))
    import local_db
    return local_db


def test_alert_dedup_window_realerts_after_the_window(tmp_path):
    """One alert must not suppress every repeat: inside the window it dedups,
    past the window it re-alerts and re-stamps (Delta's audit finding)."""
    sys.path.insert(0, str(REPO))
    import local_db
    db = local_db.LocalDB(str(tmp_path / "t.sqlite3")) if hasattr(
        local_db, "LocalDB") else None
    if db is None:  # pragma: no cover - locate the class generically
        for name in dir(local_db):
            obj = getattr(local_db, name)
            if isinstance(obj, type) and hasattr(obj, "record_alert_sent"):
                db = obj(str(tmp_path / "t.sqlite3"))
                break
    assert db is not None, "no local_db class exposes record_alert_sent"
    assert db.record_alert_sent("j", "k1", "export", {"e": "first"}) is True
    assert db.record_alert_sent("j", "k1", "export", {"e": "second"}) is False
    conn = sqlite3.connect(str(tmp_path / "t.sqlite3"))
    conn.execute("UPDATE alert_history SET sent_at = datetime('now', '-7 hours')"
                 " WHERE job_name = 'j' AND alert_key = 'k1'")
    conn.commit()
    conn.close()
    assert db.record_alert_sent("j", "k1", "export", {"e": "third"}) is True
    conn = sqlite3.connect(str(tmp_path / "t.sqlite3"))
    payload = conn.execute(
        "SELECT payload_json FROM alert_history WHERE job_name = 'j'"
        " AND alert_key = 'k1'").fetchone()[0]
    conn.close()
    assert "third" in payload  # the re-alert carries the NEW error text