"""Tests for the JOBS registry in scripts/scheduled_jobs.py.

A duplicate job name is a silent no-op: run_due iterates JOBS and appends the
name to `ran` twice, so the second row never runs while the operator believes
both cadences are live. The names are the only identity a row has (argv and
cadence are not compared), so uniqueness is enforced here rather than trusted.
"""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "scheduled_jobs.py"
_spec = importlib.util.spec_from_file_location("scheduled_jobs", SCRIPT)
sj = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sj)


def test_job_names_are_unique():
    names = [job[0] for job in sj.JOBS]
    dupes = sorted({n for n in names if names.count(n) > 1})
    assert dupes == [], f"duplicate job name(s) silently disable a row: {dupes}"


def test_every_row_points_at_a_repo_script():
    for job in sj.JOBS:
        name, argv = job[0], job[1]
        assert argv, f"{name}: argv is empty"
        target = sj.BASE_DIR / argv[0]
        assert target.exists(), f"{name}: argv[0]={argv[0]} is not in the repo"
        assert target.resolve().is_relative_to(sj.BASE_DIR.resolve()), \
            f"{name}: argv[0] escapes the repo"


def test_no_two_rows_share_the_same_every_and_offset_slot():
    # due() is (now - offset) % every < 60, so two rows with the same pair
    # always fire together and contend for the same minute (and the DB lock).
    slots = [(job[2], job[3]) for job in sj.JOBS]
    dupes = sorted({s for s in slots if slots.count(s) > 1})
    assert dupes == [], f"colliding (every_s, offset_s) slots: {dupes}"


@pytest.mark.parametrize("name", [job[0] for job in sj.JOBS])
def test_due_is_true_in_exactly_one_minute_per_period(name):
    # The registry's cadence contract: a row that is due for two minutes of
    # its period would double-run a job that also holds a lock.
    row = next(j for j in sj.JOBS if j[0] == name)
    every_s, offset_s = row[2], row[3]
    assert every_s >= 60, f"{name}: every_s below the 60s timer tick"
    assert 0 <= offset_s < every_s, f"{name}: offset outside the period"
    due_minutes = [t for t in range(0, every_s, 60) if sj.due(t, every_s, offset_s)]
    # due(t) is the half-open interval [offset, offset+60) mod every_s; exactly
    # one minute-aligned tick falls in it, the first multiple of 60 >= offset.
    expected = -(-offset_s // 60) * 60
    assert due_minutes == [expected], \
        f"{name}: due at {due_minutes}, expected exactly [{expected}]"