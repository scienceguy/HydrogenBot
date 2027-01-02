#!/usr/bin/env python3
"""GAP107-19: leases.py edge audit (EP/BVA, malformed input, exceptions, exit paths).

Primary surface is tests/test_c3_leases.py (13 tests: happy-path acquire/
release/renew/info/guard, expiry takeover, same-holder extend, only-holder
release, guard release-on-exception, guard-refuses-when-held, deploy helper)
plus deploy integration in test_v1_release.py / test_gap52_04. Those leave the
following edges open; this file fills only them (no duplication):

  * Empty / whitespace-only name or holder -> ValueError (acquire). Never tested.
  * None name/holder -> MUST raise ValueError but str() coerces to "none" (GAP,
    strict xfail).
  * TTL boundaries: 0 (expires now), negative (already expired), huge (1e300),
    +inf (blocks forever), and the exact-expiry off-by-one (expires_at == now
    is NOT > now, so the lease is stealable at the boundary).
  * Non-finite ttl (inf/nan) should be rejected (GAP, strict xfail); inf is
    currently accepted and blocks forever.
  * Name size: 1-char and 5000-char round-trip.
  * acquire strips name/holder but info does NOT strip -> lookup with
    surrounding whitespace misses (GAP, strict xfail).
  * acquire return dict keys; LeaseHeld.name attribute.
  * release/renew/info on a nonexistent name (False/False/None); renew on an
    expired lease returns False (SQL expires_at > now).
  * renew with ttl_s <= 0 returns True and sets expires_at <= now, i.e.
    shortens/zeroes the lease instead of rejecting (GAP, strict xfail).
  * guard self-reentrancy (same holder re-take extends) and the docstring
    case: guard must NOT release a successor's lease after an expiry takeover.

DRY-only: pure SQLite on a tmp_path via SUPERBOT_LEASES_DB, no network/keys/
services. ASCII only.
"""
from __future__ import annotations

import pytest

import leases


@pytest.fixture(autouse=True)
def _isolated_leases_db(monkeypatch, tmp_path):
    monkeypatch.setenv("SUPERBOT_LEASES_DB", str(tmp_path / "leases.sqlite3"))


# ---------------------------------------------------------------------------
# malformed input: empty / whitespace / null
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,holder", [
    ("", "agent-a"),
    ("   ", "agent-a"),
    ("\t\n", "agent-a"),
    ("deploy", ""),
    ("deploy", "   "),
])
def test_acquire_empty_or_whitespace_name_or_holder_raises(name, holder):
    with pytest.raises(ValueError, match="required"):
        leases.acquire(name, holder, ttl_s=10.0, now=0.0)


@pytest.mark.xfail(strict=True, reason=(
    "GAP: acquire/release/renew coerce None via str() to 'none' instead of "
    "rejecting it as required, so a None name/holder silently creates a lease "
    "named 'none'"))
def test_none_name_or_holder_should_be_rejected():
    with pytest.raises(ValueError):
        leases.acquire(None, "agent-a", ttl_s=10.0, now=0.0)
    with pytest.raises(ValueError):
        leases.acquire("deploy", None, ttl_s=10.0, now=0.0)


# ---------------------------------------------------------------------------
# TTL boundaries: zero / negative / huge / infinite / off-by-one
# ---------------------------------------------------------------------------

def test_acquire_zero_ttl_expires_immediately_and_is_stealable():
    r = leases.acquire("deploy", "agent-a", ttl_s=0.0, now=1000.0)
    assert r["expires_at"] == 1000.0
    # expires_at == now is NOT > now, so a zero-TTL lease is already stealable
    assert leases.acquire("deploy", "agent-b", ttl_s=10.0, now=1000.0)["holder"] == "agent-b"


def test_acquire_negative_ttl_is_immediately_expired():
    r = leases.acquire("deploy", "agent-a", ttl_s=-100.0, now=1000.0)
    assert r["expires_at"] == 900.0
    assert leases.acquire("deploy", "agent-b", ttl_s=10.0, now=1000.0)["holder"] == "agent-b"


def test_acquire_huge_ttl_roundtrips_and_not_expired():
    r = leases.acquire("deploy", "agent-a", ttl_s=1e300, now=0.0)
    assert r["expires_at"] == pytest.approx(1e300)
    assert leases.info("deploy", now=0.0)["expired"] is False


def test_acquire_infinite_ttl_blocks_other_holder():
    leases.acquire("deploy", "agent-a", ttl_s=float("inf"), now=1000.0)
    with pytest.raises(leases.LeaseHeld):
        leases.acquire("deploy", "agent-b", ttl_s=10.0, now=1000.0)


@pytest.mark.xfail(strict=True, reason=(
    "GAP: non-finite ttl (inf/nan) is accepted; inf blocks forever and nan "
    "yields an inconsistent expiry. Non-finite TTL should be rejected."))
@pytest.mark.parametrize("ttl", [float("inf"), float("nan")])
def test_non_finite_ttl_should_be_rejected(ttl):
    with pytest.raises(ValueError):
        leases.acquire("deploy", "agent-a", ttl_s=ttl, now=1000.0)


def test_acquire_at_exact_expiry_boundary_is_stealable_off_by_one():
    # expires_at == 1010; the guard is strict `expires_at > now`, so at
    # exactly 1010 the lease counts as expired and the next holder takes it.
    leases.acquire("deploy", "agent-a", ttl_s=10.0, now=1000.0)
    taken = leases.acquire("deploy", "agent-b", ttl_s=10.0, now=1010.0)
    assert taken["holder"] == "agent-b"


# ---------------------------------------------------------------------------
# name size: tiny and huge
# ---------------------------------------------------------------------------

def test_one_char_name_roundtrips():
    leases.acquire("x", "agent-a", ttl_s=10.0, now=0.0)
    assert leases.info("x", now=0.0)["holder"] == "agent-a"


def test_huge_5000_char_name_roundtrips():
    big = "n" * 5000
    leases.acquire(big, "agent-a", ttl_s=10.0, now=0.0)
    assert leases.info(big, now=0.0)["holder"] == "agent-a"


# ---------------------------------------------------------------------------
# strip asymmetry (GAP) and return-shape / exception attributes
# ---------------------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason=(
    "GAP: info does not strip the name while acquire does, so a lookup with "
    "surrounding whitespace misses the lease that acquire stored stripped"))
def test_info_strips_name_like_acquire_does():
    leases.acquire("  deploy  ", "agent-a", ttl_s=60.0, now=0.0)
    assert leases.info("  deploy  ", now=0.0) is not None


def test_acquire_strips_name_and_holder_on_store():
    leases.acquire("  deploy  ", "  agent-a  ", ttl_s=10.0, now=0.0)
    assert leases.info("deploy", now=0.0)["holder"] == "agent-a"


def test_acquire_returns_exact_keys():
    r = leases.acquire("deploy", "agent-a", ttl_s=10.0, now=1000.0)
    assert set(r) == {"name", "holder", "expires_at"}
    assert r["name"] == "deploy" and r["holder"] == "agent-a"


def test_leaseheld_exposes_name_holder_expires_at():
    leases.acquire("deploy", "agent-a", ttl_s=10.0, now=1000.0)
    with pytest.raises(leases.LeaseHeld) as exc:
        leases.acquire("deploy", "agent-b", ttl_s=10.0, now=1005.0)
    assert exc.value.name == "deploy"
    assert exc.value.holder == "agent-a"
    assert exc.value.expires_at == 1010.0


# ---------------------------------------------------------------------------
# missing / expired rows: release/renew/info return values
# ---------------------------------------------------------------------------

def test_release_nonexistent_returns_false():
    assert leases.release("ghost", "agent-a", now=0.0) is False


def test_renew_nonexistent_returns_false():
    assert leases.renew("ghost", "agent-a", ttl_s=10.0, now=0.0) is False


def test_info_nonexistent_returns_none():
    assert leases.info("ghost", now=0.0) is None


def test_renew_expired_lease_returns_false():
    leases.acquire("deploy", "agent-a", ttl_s=10.0, now=1000.0)  # expires 1010
    assert leases.renew("deploy", "agent-a", ttl_s=50.0, now=1010.0) is False
    # and it is still stealable
    assert leases.acquire("deploy", "agent-b", ttl_s=10.0, now=1010.0)["holder"] == "agent-b"


def test_info_expired_still_returns_row_with_flag():
    leases.acquire("deploy", "agent-a", ttl_s=10.0, now=1000.0)
    dead = leases.info("deploy", now=1011.0)
    assert dead is not None
    assert dead["holder"] == "agent-a"
    assert dead["expired"] is True
    assert set(dead) == {"name", "holder", "expires_at", "acquired_at", "expired"}


# ---------------------------------------------------------------------------
# renew non-positive TTL (GAP): should not shorten/zero the lease
# ---------------------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason=(
    "GAP: renew with ttl_s<=0 returns True and sets expires_at<=now, "
    "shortening/zeroing the live lease instead of rejecting the non-positive TTL"))
def test_renew_nonpositive_ttl_should_not_shorten():
    leases.acquire("deploy", "agent-a", ttl_s=100.0, now=1000.0)  # expires 1100
    ok = leases.renew("deploy", "agent-a", ttl_s=0.0, now=1010.0)
    assert ok is False  # a non-positive TTL cannot extend the lease


# ---------------------------------------------------------------------------
# guard semantics
# ---------------------------------------------------------------------------

def test_guard_self_reentrant_extends_then_releases(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(leases.time, "time", lambda: clock[0])
    with leases.guard("migrate", "agent-a", ttl_s=10.0) as outer:
        assert outer["expires_at"] == 1010.0
        again = leases.acquire("migrate", "agent-a", ttl_s=100.0, now=clock[0])
        assert again["expires_at"] == 1100.0  # same holder re-take extends
    assert leases.info("migrate", now=clock[0]) is None  # released on exit


def test_guard_does_not_release_successor_lease_after_takeover(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(leases.time, "time", lambda: clock[0])
    with leases.guard("deploy", "agent-a", ttl_s=10.0):
        clock[0] = 1011.0  # agent-a's lease (expires 1010) has expired
        taken = leases.acquire("deploy", "agent-b", ttl_s=10.0, now=clock[0])
        assert taken["holder"] == "agent-b"
    # exiting agent-a's guard must NOT delete agent-b's lease
    assert leases.info("deploy", now=clock[0])["holder"] == "agent-b"


# ---------------------------------------------------------------------------
# _db_path: env override, default home, directory creation
# ---------------------------------------------------------------------------

def test_db_path_env_override_and_creates_directory(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "leases.sqlite3"
    monkeypatch.setenv("SUPERBOT_LEASES_DB", str(target))
    assert leases._db_path() == str(target)
    assert (tmp_path / "nested").is_dir()


def test_db_path_default_under_home(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERBOT_LEASES_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert leases._db_path() == str(tmp_path / ".superbot" / "leases.sqlite3")
    assert (tmp_path / ".superbot").is_dir()