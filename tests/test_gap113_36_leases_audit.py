#!/usr/bin/env python3
"""GAP113-36: leases.py open-edge audit (DRY, test-only).

Prior coverage: tests/test_c3_leases.py (13 acceptance tests: second acquire
fails until release, expired takeover, same-holder retake, only-holder
release, renew-only-for-holder, info expiry flag, guard release-on-exception,
guard refuses when held, deploy helper) and test_gap107_19_gap107_leases_audit.py
(empty/whitespace/None acquire, TTL 0/negative/huge/inf/exact boundary,
non-finite ttl, 1-char/5000-char names, info strip xfail, return keys,
LeaseHeld attrs, missing/expired rows, renew non-positive xfail, guard
reentrancy/successor, _db_path env/default).

This file pins only what those leave open:

- renew extends expires_at from `now` but never touches acquired_at, so the
  original acquisition time survives a renew; a same-holder re-acquire DOES
  overwrite acquired_at (the UPSERT).
- info at the exact expiry instant still returns the row with expired True
  (the flag is `expires_at <= now`, while acquire's steal test is strict).
- LeaseHeld's message format: name is repr'd, holder is not, and the expiry is
  formatted with :.0f (integer seconds), not the stored float.
- guard with ttl_s=0 acquires an immediately stealable lease: another holder
  takes the name inside the block, and the guard exit's release (holder-a) does
  not delete the successor's lease.
- guard swallows release errors in its finally, so a raising release cannot
  mask the body's exception (and cannot turn a clean body into a failure).
- concurrent acquires: BEGIN IMMEDIATE gives exactly one winner.
- _db_path: an empty SUPERBOT_LEASES_DB falls back to the default, and a bare
  filename (no dirname) returns a relative path without creating ~/.superbot.

GAP documents (strict xfail, same family as the prior file's info-strip xfail):
- release/renew do not strip name/holder while acquire does, so a lookup with
  surrounding whitespace misses the lease.
- release/renew coerce None via str() to "none" instead of rejecting it.

DRY-only: pure SQLite on a tmp_path via SUPERBOT_LEASES_DB, mocked/frozen
clock only, no network/keys/services. ASCII only.
"""

from __future__ import annotations

import threading

import pytest

import leases


@pytest.fixture(autouse=True)
def _isolated_leases_db(monkeypatch, tmp_path):
    monkeypatch.setenv("SUPERBOT_LEASES_DB", str(tmp_path / "leases.sqlite3"))


# ------------------------------------------- renew / re-acquire acquired_at


def test_renew_leaves_acquired_at_at_original_acquisition():
    """renew extends expires_at from now but keeps the original acquired_at."""
    leases.acquire("deploy", "agent-a", ttl_s=100.0, now=1000.0)
    assert leases.renew("deploy", "agent-a", ttl_s=10.0, now=1050.0) is True

    info = leases.info("deploy", now=1050.0)
    assert info["expires_at"] == 1060.0
    assert info["acquired_at"] == 1000.0


def test_acquire_same_holder_live_updates_acquired_at():
    """A same-holder re-acquire is an UPSERT: acquired_at moves to now."""
    leases.acquire("deploy", "agent-a", ttl_s=100.0, now=1000.0)
    leases.acquire("deploy", "agent-a", ttl_s=10.0, now=1050.0)

    info = leases.info("deploy", now=1050.0)
    assert info["holder"] == "agent-a"
    assert info["expires_at"] == 1060.0
    assert info["acquired_at"] == 1050.0


# ------------------------------------------------------------- info boundary


def test_info_at_exact_expiry_is_flagged_expired_row_present():
    """At expires_at == now the row still exists and expired is True (<=)."""
    leases.acquire("deploy", "agent-a", ttl_s=10.0, now=1000.0)

    dead = leases.info("deploy", now=1010.0)
    assert dead is not None
    assert dead["holder"] == "agent-a"
    assert dead["expires_at"] == 1010.0
    assert dead["expired"] is True


# ---------------------------------------------------------- LeaseHeld message


def test_leaseheld_message_formats_name_and_expiry():
    """The message repr's the name, prints the holder plainly, and rounds the
    expiry to integer seconds with :.0f."""
    leases.acquire("deploy", "agent-a", ttl_s=10.0, now=1000.0)
    with pytest.raises(leases.LeaseHeld) as exc:
        leases.acquire("deploy", "agent-b", ttl_s=10.0, now=1005.0)

    assert str(exc.value) == "lease 'deploy' held by agent-a until 1010"
    assert exc.value.name == "deploy"
    assert exc.value.holder == "agent-a"
    assert exc.value.expires_at == 1010.0


# ------------------------------------------------------- guard ttl 0 / swallow


def test_guard_zero_ttl_is_stealable_during_block_and_keeps_successor(monkeypatch):
    """ttl_s=0 makes the guard's lease immediately stealable; the successor
    survives the guard exit because release only deletes the guard holder's row."""
    clock = [1000.0]
    monkeypatch.setattr(leases.time, "time", lambda: clock[0])

    with leases.guard("deploy", "agent-a", ttl_s=0.0) as lease:
        assert lease["expires_at"] == 1000.0
        taken = leases.acquire("deploy", "agent-b", ttl_s=10.0, now=clock[0])
        assert taken["holder"] == "agent-b"

    assert leases.info("deploy", now=clock[0])["holder"] == "agent-b"


@pytest.mark.parametrize("body", ["ok", "raise"])
def test_guard_swallows_release_errors(monkeypatch, body):
    """A raising release in the finally is swallowed and cannot mask the body."""

    calls = []

    def fake_release(name, holder):
        calls.append((name, holder))
        raise RuntimeError("release failed")

    monkeypatch.setattr(leases, "release", fake_release)

    if body == "ok":
        with leases.guard("deploy", "agent-a", ttl_s=10.0):
            pass
    else:
        with pytest.raises(ValueError, match="body"):
            with leases.guard("deploy", "agent-a", ttl_s=10.0):
                raise ValueError("body")

    assert calls == [("deploy", "agent-a")]


# ------------------------------------------------------------- concurrency


def test_concurrent_acquire_single_winner():
    """BEGIN IMMEDIATE lets exactly one of 8 simultaneous acquires win."""
    results = []
    barrier = threading.Barrier(8)

    def attempt(index):
        barrier.wait()
        try:
            leases.acquire("race", "t%d" % index, ttl_s=30.0, now=1000.0)
            results.append(("ok", index))
        except leases.LeaseHeld:
            results.append(("held", index))
        except Exception as exc:  # pragma: no cover - surface unexpected errors
            results.append(("err", index, type(exc).__name__))

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    winners = [r for r in results if r[0] == "ok"]
    assert len(winners) == 1
    assert all(r[0] in ("ok", "held") for r in results)

    info = leases.info("race", now=1000.0)
    winner = winners[0][1]
    info = leases.info("race", now=1000.0)
    assert info["holder"] == "t%d" % winner
    assert info["expires_at"] == 1030.0


# ------------------------------------------------------------- GAP documents


@pytest.mark.xfail(strict=True, reason=(
    "GAP: release/renew do not strip name/holder while acquire does, so a "
    "lookup with surrounding whitespace misses the lease that acquire stored "
    "stripped (same family as the info-strip xfail in GAP107-19)"))
def test_release_and_renew_strip_name_and_holder_like_acquire():
    leases.acquire("  deploy  ", "  agent-a  ", ttl_s=60.0, now=0.0)
    assert leases.release("  deploy  ", "  agent-a  ", now=0.0) is True
    leases.acquire("deploy2", "agent-a", ttl_s=60.0, now=0.0)
    assert leases.renew("  deploy2  ", "agent-a", ttl_s=5.0, now=1.0) is True


@pytest.mark.xfail(strict=True, reason=(
    "GAP: release/renew coerce None via str() to 'none' instead of rejecting "
    "it as required (same family as the acquire None xfail in GAP107-19)"))
def test_release_and_renew_none_name_or_holder_should_be_rejected():
    with pytest.raises(ValueError):
        leases.release(None, "agent-a", now=0.0)
    with pytest.raises(ValueError):
        leases.renew(None, "agent-a", ttl_s=5.0, now=1.0)


# ------------------------------------------------------------------ _db_path


def test_db_path_empty_env_falls_back_to_default(tmp_path, monkeypatch):
    """An empty SUPERBOT_LEASES_DB is falsy and falls back to the default path."""
    home = tmp_path / "home"
    monkeypatch.setenv("SUPERBOT_LEASES_DB", "")
    monkeypatch.setenv("HOME", str(home))

    assert leases._db_path() == str(home / ".superbot" / "leases.sqlite3")
    assert (home / ".superbot").is_dir()


def test_db_path_bare_filename_does_not_create_home_directory(tmp_path, monkeypatch):
    """A bare filename has no dirname, so no directory (and no ~/.superbot) is made."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SUPERBOT_LEASES_DB", "bare.sqlite3")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    assert leases._db_path() == "bare.sqlite3"
    assert not (tmp_path / "home").exists()

