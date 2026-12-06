"""Recorder credential-resolution contract (Zeta lane, 2026-12-05).

Both recorders that authenticate must resolve credentials through a named
chain and must NEVER run unauthenticated by accident:

* kalshi_depth_recorder: env KALSHI_KEY_ID -> ~/.secrets/bw mirror ->
  /etc/hydrogenbot/kalshi.env, and the foregone tree is never consulted
  (covered by tests/test_kalshi_depth_recorder_runtime.py).
* poly_us_recorder: polymarket_us_client._load_key_id/_load_secret_key
  (env -> ~/.secrets/bw/polymarket_*.json) must produce BOTH values, because
  PolyStream degrades silently without them (poly_us_stream.py:78).

Deterministic, no network, no key value is read or printed.
"""
import sys
from pathlib import Path

import pytest  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Import the tracker's copy (scripts/ is not a package) and restore sys.path
# afterwards: removing a scripts/ entry another test module inserted breaks
# its later lazy imports (house pattern, 2026-12-04).
_SCRIPTS = str(Path(__file__).resolve().parents[1] / "scripts")
_PATH_BEFORE = list(sys.path)
sys.path.insert(0, _SCRIPTS)
import poly_us_recorder as pur  # noqa: E402
import polymarket_us_client as puc  # noqa: E402

sys.path[:] = _PATH_BEFORE


def test_make_stream_raises_when_the_key_id_does_not_resolve(monkeypatch):
    """The silent-None path: an unresolved key id used to build a PolyStream
    that never connects, so the recorder heart-beated connected=False forever
    while writing nothing."""
    monkeypatch.setattr(puc, "_load_key_id", lambda: "")
    monkeypatch.setattr(puc, "_load_secret_key", lambda: "secret")
    with pytest.raises(RuntimeError) as err:
        pur.make_stream()
    assert "CREDENTIALS_UNAVAILABLE" in str(err.value)


def test_make_stream_raises_when_the_secret_does_not_resolve(monkeypatch):
    monkeypatch.setattr(puc, "_load_key_id", lambda: "key-id")
    monkeypatch.setattr(puc, "_load_secret_key", lambda: "")
    with pytest.raises(RuntimeError) as err:
        pur.make_stream()
    assert "CREDENTIALS_UNAVAILABLE" in str(err.value)


def test_make_stream_passes_both_resolved_credentials(monkeypatch):
    """A half-resolved chain is not enough: both values reach the stream."""
    monkeypatch.setattr(puc, "_load_key_id", lambda: "key-id")
    monkeypatch.setattr(puc, "_load_secret_key", lambda: "secret")
    stream = pur.make_stream()
    assert stream.key_id == "key-id"
    assert stream.secret_key == "secret"
    assert stream._has_creds is True
    stream.stop()


def test_client_loaders_report_empty_rather_than_none(monkeypatch, tmp_path):
    """The loaders' contract is "" (never None) so a caller cannot mistake an
    unresolved source for a usable value; make_stream() is the gate that
    turns "" into a failure."""
    monkeypatch.delenv("POLYMARKET_KEY_ID", raising=False)
    monkeypatch.delenv("POLYMARKET_SECRET_KEY", raising=False)
    monkeypatch.setenv("BW_DIR", str(tmp_path / "no-mirror-here"))
    monkeypatch.setattr(puc, "POLYMARKET_KEY_ID", "")
    monkeypatch.setattr(puc, "POLYMARKET_SECRET_KEY", "")
    assert puc._load_key_id() == ""
    assert puc._load_secret_key() == ""
    with pytest.raises(RuntimeError):
        pur.make_stream()