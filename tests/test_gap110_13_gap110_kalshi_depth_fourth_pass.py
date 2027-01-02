#!/usr/bin/env python3
"""GAP110-13 fourth-pass edge audit: kalshi depth recorder.

TARGET SUBSTITUTION (recorded): the directive names `kalshi_depth.py`, but no
such file exists in the tree (tracked or untracked). The tracked
implementation of the kalshi-depth pipeline is
`scripts/kalshi_depth_recorder.py` (887 lines, the evidence-plane recorder of
record: L2/top-of-book capture, snapshot+delta book reconstruction, markout
attachment, lock/standby, rollover). This file audits THAT module; the
substitution is recorded here and in the coordination finding.

Coverage map BEFORE writing (no duplicates):
- test_kalshi_depth_recorder_runtime.py: kalshi_key_id precedence (env ->
  mirror -> /etc file) and None-when-all-fail, key-id constants, no foregone
  tree.
- test_gap64_08 / test_gap65_04 / test_gap100_04: apply_snapshot/apply_delta
  happy paths, unknown-ticker delta False, to-zero removal, log_trade counter
  and happy fields, ack_sid nested/top-level/non-dict/top-overrides-nested,
  subscribe_payload sorting, refresh_diff empty sets, _write standby discard
  and write_fails, heartbeat row_age with a set last_write_ms, try_primary
  flock-held, __roll__ mocked rotation (6 os.replace calls).
- test_kalshi_depth_l2_recorder.py: L2_RECORD on/off gating in
  record_book_msg, write_fails in the heartbeat string.
- test_kalshi_depth_trade_markout.py: markout attachment at exactly
  MARKOUT_BOOK_MAX_AGE_MS and omission at MAX+1.

OPEN EDGES ADDED HERE ONLY (all verified against the real module):
1. _key_id_from_mirror permission matrix: 0600/0400 accepted, 0640/0604/0666/
   0444 refused (mode & 0o077), 0000 unreadable -> None, missing -> None.
2. _key_id_from_mirror a NUMERIC "value" raises AttributeError (the except
   catches only OSError/ValueError) - recorded GAP, no validation.
3. _key_id_from_file: empty value returns '' (not None); quoted value
   stripped; first KALSHI_KEY_ID line wins; an indented line is ignored.
4. kalshi_key_id empty-string env value falls through (falsy, not None) to
   the mirror, then the /etc file - patched helpers, no real secrets read.
5. ws_auth_headers short-circuits BEFORE reading the key: empty key id with a
   garbage PEM present returns {}, and a valid key id with a missing PEM
   returns {} - the two distinct branches.
6. ws_auth_headers real RSA-PSS/SHA256 signature over f"{ts}GET{WS_PATH}"
   verifies with the generated public key (their test mocks the key and
   signature, so the real crypto construction is untested).
7. ws_auth_headers garbage PEM raises ValueError uncaught - recorded GAP
   (upstream run_connection->main turns it into a CONN_ERR retry loop).
8. _series prefix matching, not exact: "KXBTC15M2" -> KXBTC15M; case-sensitive
   ("kxbtc15m" -> None); "XYZ"/"" -> None.
9. apply_snapshot with an OMITTED no_dollars_fp key silently wipes a
   previously populated NO side (no log/flag).
10. apply_snapshot duplicate price last-wins (dict) and a 0.00 size level is
    RETAINED in the book (no pop on the snapshot path).
11. apply_delta: a zero delta is a NO-OP (level unchanged); an overshoot
    removes the level without clamping to 0; a positive delta on a missing
    price creates the level.
12. log_book one-sided books: bids-only writes null ask fields and does NOT
    update last_top; asks-only symmetric.
13. log_trade fallbacks: numeric yes_price_dollars with no "price" key writes
    price None; neither count_fp nor size writes size None; count_fp ""/0 fall
    back to "size" but the STRING "0.00" is truthy and yields 0.0 ignoring
    "size"; "1.00" yields 1.0 contracts.
14. __roll__ keeps SIX segments on disk (.1-.6), not five - the loop's
    range(5,0,-1) shifts .5->.6 and never reclaims it (their test is mocked
    and asserts call count, not the on-disk set).
15. try_primary proceeds and overwrites the lock file when the content is
    malformed (ValueError caught) or the recorded pid is DEAD (ESRCH) - only
    a live foreign pid blocks.
16. _pid_alive accepts a bool (isinstance(True, int)) and passes it to
    os.kill as pid 1; 0/negative/non-int return False without calling kill.
17. log_l2 is UNGATED by L2_RECORD despite its docstring "L2 mode only" -
    the gate lives in record_book_msg; a direct call writes (recorded GAP).
18. heartbeat_fields: last_write_ms == 0 -> row_age_s=-1.0 sentinel; rates
    are deltas/HEARTBEAT_S (60 books/60s -> 1.0, 120/60 -> 2.0); mode string.
19. ws_auth_headers has no Ed25519 branch: Kalshi's default key type is
    Ed25519 (docs.kalshi.com/getting_started/api_keys, 2 fresh web searches
    2026-01-02) but the function always signs RSA-PSS/SHA256, so a default-key
    handshake raises TypeError - recorded GAP, no production fix.

DRY-only, ASCII, compile-clean. Pure/mocked fixtures, tmp paths, a generated
throwaway RSA key for the signature test, no live network/keys/services,
no production edits, no real secrets read.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path("/opt/HydrogenBot")
SCRIPTS = REPO / "scripts"
TARGET = SCRIPTS / "kalshi_depth_recorder.py"

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


@pytest.fixture(scope="session")
def kdr(tmp_path_factory):
    """Load the recorder once. The import-time OUT_DIR makedirs is redirected
    to a session tmp dir (the env knob) so the load touches no real path; the
    env var is restored afterwards."""
    d = tmp_path_factory.mktemp("kdr_import")
    old = os.environ.get("KALSHI_DEPTH_OUT_DIR")
    os.environ["KALSHI_DEPTH_OUT_DIR"] = str(d)
    try:
        spec = importlib.util.spec_from_file_location("kdr_gap110_13", TARGET)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("KALSHI_DEPTH_OUT_DIR", None)
        else:
            os.environ["KALSHI_DEPTH_OUT_DIR"] = old
    return mod


@pytest.fixture
def rec(kdr, tmp_path, monkeypatch):
    """A Recorder with OUT_DIR/LOCK_PATH redirected to a fresh tmp dir."""
    monkeypatch.setattr(kdr, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(kdr, "LOCK_PATH", str(tmp_path / ".recorder.lock"))
    return kdr.Recorder()


def _read_jsonl(path):
    p = Path(path)
    return [json.loads(l) for l in open(p)] if p.exists() else []


def _snapshot(rec, ticker, yes=None, no=None):
    msg = {"market_ticker": ticker}
    if yes is not None:
        msg["yes_dollars_fp"] = yes
    if no is not None:
        msg["no_dollars_fp"] = no
    rec.apply_snapshot(msg)


# ---------------------------------------------------------------------------
# 1-2. _key_id_from_mirror permission matrix and value edges
# ---------------------------------------------------------------------------

def test_key_id_from_mirror_permission_matrix(kdr, tmp_path, monkeypatch):
    """Group/other bits refuse; owner-only (0400) and 0600 accept; 0000 and a
    missing file are None. The security rule is mode & 0o077."""
    monkeypatch.setattr(kdr, "KEY_ID_MIRROR", str(tmp_path / "unused.json"))
    good = tmp_path / "good.json"
    good.write_text('{"value": "KXID"}')
    cases = {
        0o600: "KXID",
        0o400: "KXID",   # owner read only: accepted (no group/other bits)
        0o640: None,     # group read
        0o604: None,     # other read
        0o666: None,     # group+other read
        0o444: None,     # other read
        0o000: None,     # unreadable by us -> OSError
    }
    for mode, expected in cases.items():
        p = tmp_path / f"m{mode:o}.json"
        p.write_text('{"value": "KXID"}')
        os.chmod(p, mode)
        assert kdr._key_id_from_mirror(str(p)) == expected, oct(mode)
    assert kdr._key_id_from_mirror(str(tmp_path / "missing.json")) is None


def test_key_id_from_mirror_numeric_value_raises_recorded_gap(kdr, tmp_path):
    """GAP (recorded, no production fix): a numeric "value" in the mirror JSON
    raises AttributeError ('int' has no 'strip'); the except catches only
    OSError/ValueError. kalshi_key_id would propagate it. Null/0/missing and
    invalid JSON still return None."""
    p = tmp_path / "numeric.json"
    p.write_text('{"value": 12345}')
    os.chmod(p, 0o600)  # 0644 would be refused by the 0o077 guard before parsing
    with pytest.raises(AttributeError):
        kdr._key_id_from_mirror(str(p))
    assert kdr._key_id_from_mirror(str(_w(tmp_path, "null.json", '{"value": null}'))) is None
    assert kdr._key_id_from_mirror(str(_w(tmp_path, "zero.json", '{"value": 0}'))) is None
    assert kdr._key_id_from_mirror(str(_w(tmp_path, "bad.json", "{not json"))) is None


def _w(tmp_path, name, content):
    p = tmp_path / name
    p.write_text(content)
    return p


# ---------------------------------------------------------------------------
# 3-4. _key_id_from_file formatting edges and kalshi_key_id fallthrough
# ---------------------------------------------------------------------------

def test_key_id_from_file_empty_value_and_formatting(kdr, tmp_path):
    """Empty value returns '' (not None); quoted values are stripped; the
    first KALSHI_KEY_ID line wins; an indented line is ignored (not
    startswith). Missing file -> None."""
    def env(content):
        p = tmp_path / "e.env"
        p.write_text(content)
        return str(p)

    assert kdr._key_id_from_file(env("KALSHI_KEY_ID=\n")) == ""
    assert kdr._key_id_from_file(env('KALSHI_KEY_ID="K2"\n')) == "K2"
    assert kdr._key_id_from_file(
        env("KALSHI_KEY_ID=K1\nKALSHI_KEY_ID=K2\n")) == "K1"
    assert kdr._key_id_from_file(
        env(" KALSHI_KEY_ID=K3\nKALSHI_KEY_ID=K4\n")) == "K4"
    assert kdr._key_id_from_file(str(tmp_path / "nope.env")) is None


def test_kalshi_key_id_empty_env_falls_through(kdr, monkeypatch):
    """An EMPTY KALSHI_KEY_ID is falsy, so it falls through to the mirror and
    then the /etc file (not treated as a value). Helpers patched; no real
    secrets are read."""
    monkeypatch.setenv("KALSHI_KEY_ID", "")
    monkeypatch.setattr(kdr, "_key_id_from_mirror", lambda p: "FROM_MIRROR")
    monkeypatch.setattr(kdr, "_key_id_from_file", lambda p: "FROM_ENVFILE")
    assert kdr.kalshi_key_id() == "FROM_MIRROR"

    monkeypatch.setattr(kdr, "_key_id_from_mirror", lambda p: "")
    assert kdr.kalshi_key_id() == "FROM_ENVFILE"

    monkeypatch.setenv("KALSHI_KEY_ID", "FROM_ENV")
    assert kdr.kalshi_key_id() == "FROM_ENV"


# ---------------------------------------------------------------------------
# 5-7. ws_auth_headers branches, real signature, garbage PEM
# ---------------------------------------------------------------------------

def _gen_rsa_pem(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    p = tmp_path / "key.pem"
    p.write_bytes(pem)
    return key, p


def test_ws_auth_headers_short_circuits_before_reading_key(kdr, tmp_path, monkeypatch):
    """Empty key id returns {} even when a garbage PEM exists at KEY_PATH (it
    must not open/parse it), and a valid key id with a missing PEM returns
    {} via the exists check."""
    bad = tmp_path / "bad.pem"
    bad.write_text("not a pem")
    monkeypatch.setattr(kdr, "KEY_PATH", str(bad))
    monkeypatch.setattr(kdr, "kalshi_key_id", lambda: "")
    assert kdr.ws_auth_headers() == {}

    monkeypatch.setattr(kdr, "kalshi_key_id", lambda: "KID")
    monkeypatch.setattr(kdr, "KEY_PATH", str(tmp_path / "missing.pem"))
    assert kdr.ws_auth_headers() == {}


def test_ws_auth_headers_real_signature_verifies(kdr, tmp_path, monkeypatch):
    """Real RSA-PSS/SHA256 over f'{ts}GET{WS_PATH}' verifies with the public
    key; the timestamp is a current ms value and the key id header is right."""
    key, pem = _gen_rsa_pem(tmp_path)
    monkeypatch.setattr(kdr, "KEY_PATH", str(pem))
    monkeypatch.setattr(kdr, "kalshi_key_id", lambda: "TESTKID")
    from cryptography.hazmat.primitives import hashes, padding
    import base64

    headers = kdr.ws_auth_headers()
    assert set(headers) == {
        "KALSHI-ACCESS-KEY",
        "KALSHI-ACCESS-SIGNATURE",
        "KALSHI-ACCESS-TIMESTAMP",
    }
    assert headers["KALSHI-ACCESS-KEY"] == "TESTKID"
    ts = headers["KALSHI-ACCESS-TIMESTAMP"]
    assert abs(int(ts) - kdr.now_ms()) < 5000
    sig = base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"])
    from cryptography.hazmat.primitives.asymmetric import padding
    key.public_key().verify(
        sig,
        f"{ts}GET{kdr.WS_PATH}".encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )  # raises if the construction is wrong


def test_ws_auth_headers_garbage_pem_raises_recorded_gap(kdr, tmp_path, monkeypatch):
    """GAP (recorded, no production fix): a KEY_PATH that exists but is not a
    PEM makes load_pem_private_key raise ValueError, uncaught by ws_auth_headers.
    Upstream run_connection->main catches it as CONN_ERR and retries."""
    p = tmp_path / "garbage.pem"
    p.write_text("not a pem")
    monkeypatch.setattr(kdr, "KEY_PATH", str(p))
    monkeypatch.setattr(kdr, "kalshi_key_id", lambda: "KID")
    with pytest.raises(ValueError):
        kdr.ws_auth_headers()


# ---------------------------------------------------------------------------
# 8. _series prefix / case edges
# ---------------------------------------------------------------------------

def test_series_prefix_match_and_case_sensitivity(rec):
    """_series is a PREFIX match, not exact: 'KXBTC15M2' maps to KXBTC15M.
    It is case-sensitive ('kxbtc15m' -> None); unknown/empty -> None."""
    assert rec._series("KXBTC15M") == "KXBTC15M"
    assert rec._series("KXBTC15M-260101") == "KXBTC15M"
    assert rec._series("KXBTC15M2") == "KXBTC15M"  # prefix, not exact
    assert rec._series("KXETH15M-X") == "KXETH15M"
    assert rec._series("kxbtc15m") is None  # case-sensitive
    assert rec._series("XYZ") is None
    assert rec._series("") is None


# ---------------------------------------------------------------------------
# 9-11. apply_snapshot/apply_delta edges
# ---------------------------------------------------------------------------

def test_apply_snapshot_omitted_side_key_silently_wipes_populated_side(rec):
    """A snapshot that omits no_dollars_fp replaces the book and silently
    wipes a previously populated NO side (no log/flag); the YES side is
    replaced too. Pinned as behaviour, no production change."""
    t = "KXBTC15M-T1"
    _snapshot(rec, t, yes=[["0.50", "10.00"]], no=[["0.60", "3.00"]])
    assert rec.books[t] == {"yes": {50: 1000}, "no": {60: 300}}
    _snapshot(rec, t, yes=[["0.55", "7.00"]])  # no_dollars_fp omitted
    assert rec.books[t]["no"] == {}  # wiped silently
    assert rec.books[t]["yes"] == {55: 700}


def test_apply_snapshot_duplicate_price_last_wins_zero_size_kept(rec):
    """Duplicate prices in one side last-wins (dict); a 0.00 size level is
    RETAINED in the book on the snapshot path (no pop, unlike apply_delta)."""
    t = "KXBTC15M-T2"
    _snapshot(rec, t, yes=[["0.50", "1.00"], ["0.50", "2.00"], ["0.40", "0.00"]])
    assert rec.books[t]["yes"] == {50: 200, 40: 0}


def test_apply_delta_zero_noop_and_overshoot_removes_without_clamp(rec):
    """Zero delta is a NO-OP (level unchanged, not removed); an overshoot
    removes the level with NO clamp to 0; a positive delta on a missing price
    creates the level. (To-zero removal is covered elsewhere.)"""
    t = "KXBTC15M-T3"
    _snapshot(rec, t, yes=[["0.50", "10.00"]])
    assert rec.apply_delta({"market_ticker": t, "side": "yes",
                           "price_dollars": "0.50",
                           "delta_fp": "0.00"}) is True
    assert rec.books[t]["yes"] == {50: 1000}  # no-op

    rec.apply_delta({"market_ticker": t, "side": "yes",
                    "price_dollars": "0.50", "delta_fp": "-20.00"})
    assert rec.books[t]["yes"] == {}  # overshoot removed, no clamp

    rec.apply_delta({"market_ticker": t, "side": "yes",
                    "price_dollars": "0.60", "delta_fp": "3.00"})
    assert rec.books[t]["yes"] == {60: 300}  # new level created


# ---------------------------------------------------------------------------
# 12-13. log_book one-sided and log_trade fallbacks
# ---------------------------------------------------------------------------

def test_log_book_one_sided_nulls_and_no_last_top(kdr, rec, tmp_path):
    """One-sided books write a row with null sides on the missing side and do
    NOT update last_top (which needs both bids and asks). Bids-only and
    asks-only both pinned."""
    bids_only = "KXBTC15M-B"
    _snapshot(rec, bids_only, yes=[["0.40", "10.00"], ["0.30", "5.00"]])
    rec.log_book(bids_only, 1000)
    row = _read_jsonl(Path(kdr.OUT_DIR) / "book_kxbtc15m.jsonl")[-1]
    assert row["yes_bid"] == 40 and row["yes_bid_size"] == 10.0
    assert row["yes_ask"] is None and row["ask_l1"] is None and row["ask_s1"] is None
    assert "KXBTC15M-B" not in rec.last_top

    asks_only = "KXBTC15M-A"
    _snapshot(rec, asks_only, no=[["0.60", "3.00"]])  # no yes side
    rec.log_book(asks_only, 2000)
    row = _read_jsonl(Path(kdr.OUT_DIR) / "book_kxbtc15m.jsonl")[-1]
    assert row["yes_bid"] is None and row["bid_l1"] is None and row["bid_s1"] is None
    assert row["yes_ask"] == 40 and row["ask_s1"] == 3.0  # 100-60
    assert "KXBTC15M-A" not in rec.last_top


def test_log_trade_price_size_fallbacks(kdr, rec, tmp_path):
    """log_trade field fallbacks: a numeric yes_price_dollars with no 'price'
    key writes price None; neither count_fp nor size writes size None; a falsy
    count_fp ('' or 0) falls back to 'size', but the STRING '0.00' is truthy
    and yields 0.0 ignoring 'size'; '1.00' yields 1.0."""
    t = "KXBTC15M-T"

    def last_row():
        return _read_jsonl(Path(kdr.OUT_DIR) / "trade_kxbtc15m.jsonl")[-1]

    rec.log_trade({"market_ticker": t, "yes_price_dollars": 0.51}, 1000)
    assert last_row()["price"] is None

    rec.log_trade({"market_ticker": t, "yes_price_dollars": "0.51"}, 1000)
    assert last_row()["size"] is None

    rec.log_trade({"market_ticker": t, "yes_price_dollars": "0.51",
                   "count_fp": "", "size": 7}, 1000)
    assert last_row()["size"] == 7

    rec.log_trade({"market_ticker": t, "yes_price_dollars": "0.51",
                   "count_fp": 0, "size": 7}, 1000)
    assert last_row()["size"] == 7

    rec.log_trade({"market_ticker": t, "yes_price_dollars": "0.51",
                   "count_fp": "0.00", "size": 7}, 1000)
    assert last_row()["size"] == 0.0  # string truthy -> no fallback

    rec.log_trade({"market_ticker": t, "yes_price_dollars": "0.51",
                   "count_fp": "1.00"}, 1000)
    assert last_row()["size"] == 1.0


# ---------------------------------------------------------------------------
# 14. __roll__ on-disk retention (six segments, not five)
# ---------------------------------------------------------------------------

def test_roll_keeps_six_segments_on_disk(kdr, tmp_path, monkeypatch):
    """REAL rolls: the loop range(5,0,-1) shifts .5->.6 and never reclaims
    it, so six segments (.1-.6) are retained, not five. Their test mocks
    os.replace and asserts the call count, not the on-disk set."""
    monkeypatch.setattr(kdr, "ROLL_BYTES", 100)
    monkeypatch.setattr(kdr.recorder_retention, "retain_async",
                        lambda *a, **k: None)
    p = tmp_path / "f.jsonl"
    for _ in range(8):
        p.write_text("x" * 200)  # recreate the current each cycle
        kdr.__roll__(str(p))
    names = sorted(x.name for x in tmp_path.iterdir())
    assert names == [f"f.jsonl.{i}" for i in range(1, 7)]
    assert "f.jsonl" not in names


# ---------------------------------------------------------------------------
# 15. try_primary with malformed / dead lock content
# ---------------------------------------------------------------------------

def test_try_primary_malformed_or_dead_lock_proceeds(kdr, rec, tmp_path):
    """try_primary proceeds and overwrites the lock file when the content is
    malformed (ValueError caught) or the recorded pid is DEAD (ESRCH); only a
    LIVE foreign pid blocks."""
    lock = Path(kdr.LOCK_PATH)

    lock.write_text("not-a-pid")
    fd = kdr.try_primary()
    assert fd is not None
    assert lock.read_text().strip() == str(os.getpid())
    os.close(fd)

    child = subprocess.Popen(["true"])
    child.wait()
    lock.write_text(str(child.pid))
    fd = kdr.try_primary()
    assert fd is not None  # dead pid -> proceeds
    assert lock.read_text().strip() == str(os.getpid())
    os.close(fd)


# ---------------------------------------------------------------------------
# 16. _pid_alive bool quirk
# ---------------------------------------------------------------------------

def test_pid_alive_bool_accepted_as_int(kdr, monkeypatch):
    """_pid_alive(True) passes the isinstance(pid, int) check (bool is an int
    subclass) and calls os.kill with pid True (== 1). 0/negative/non-int
    return False without calling kill."""
    calls = []
    real_kill = os.kill

    def fake_kill(pid, sig):
        calls.append((pid, sig))
        return 0

    monkeypatch.setattr(kdr.os, "kill", fake_kill)
    assert kdr._pid_alive(True) is True
    assert calls == [(True, 0)]
    calls.clear()
    assert kdr._pid_alive(0) is False
    assert kdr._pid_alive(-1) is False
    assert kdr._pid_alive("1") is False
    assert calls == []  # no kill call for the non-positive/non-int cases
    monkeypatch.setattr(kdr.os, "kill", real_kill)


# ---------------------------------------------------------------------------
# 17. log_l2 direct-call ungated (recorded GAP)
# ---------------------------------------------------------------------------

def test_log_l2_direct_call_ungated_recorded_gap(kdr, rec, tmp_path, monkeypatch):
    """GAP (recorded, no production fix): log_l2's docstring says 'L2 mode
    only' but the function has no L2_RECORD gate; only record_book_msg gates
    it. A direct call with L2_RECORD False still writes an l2 row."""
    monkeypatch.setattr(kdr, "L2_RECORD", False)
    t = "KXBTC15M-L2"
    _snapshot(rec, t, yes=[["0.40", "10.00"]], no=[["0.60", "3.00"]])
    rec.log_l2({"market_ticker": t, "price_dollars": "0.50",
                "delta_fp": "1.00", "side": "yes"}, 7000)
    rows = _read_jsonl(Path(kdr.OUT_DIR) / "l2_kxbtc15m.jsonl")
    assert len(rows) == 1
    assert rows[0]["type"] == "l2"
    assert rows[0]["yes"] == [[40, 1000]]
    assert rows[0]["no"] == [[40, 300]]


# ---------------------------------------------------------------------------
# 19. ws_auth_headers Ed25519 default key (recorded GAP, web-research backed)
# ---------------------------------------------------------------------------

def test_ws_auth_headers_ed25519_default_key_raises_recorded_gap(kdr, tmp_path, monkeypatch):
    """GAP (recorded, no production fix): Kalshi's default API key type is
    Ed25519 (docs.kalshi.com/getting_started/api_keys; 2 fresh web searches
    2026-01-02), but ws_auth_headers always signs RSA-PSS/SHA256, so an
    Ed25519 key raises TypeError ('Ed25519PrivateKey.sign() takes 1 positional
    arguments but 3 were given'). A production change would need a key-type
    branch; none is applied here."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    p = tmp_path / "ed25519.pem"
    p.write_bytes(pem)
    monkeypatch.setattr(kdr, "KEY_PATH", str(p))
    monkeypatch.setattr(kdr, "kalshi_key_id", lambda: "KID")
    with pytest.raises(TypeError):
        kdr.ws_auth_headers()


# ---------------------------------------------------------------------------
# 18. heartbeat_fields never-written sentinel and rates
# ---------------------------------------------------------------------------

def test_heartbeat_fields_never_written_minus_one_and_rates(kdr, rec):
    """last_write_ms == 0 -> row_age_s=-1.0 (never written); rates are
    counters/HEARTBEAT_S; mode reflects standby. (A set last_write_ms age is
    covered by test_gap65_04.)"""
    h = kdr.heartbeat_fields(rec, 0, 0)
    assert "row_age_s=-1.0" in h
    assert "mode=primary" in h

    rec.last_write_ms = kdr.now_ms()
    assert "row_age_s=0.0" in kdr.heartbeat_fields(rec, 0, 0)

    rec.books_logged = 60
    rec.trades_logged = 120
    h = kdr.heartbeat_fields(rec, 0, 0)
    assert "books/s=1.0" in h and "trades/s=2.0" in h

    rec.standby = True
    assert "mode=standby" in kdr.heartbeat_fields(rec, 0, 0)