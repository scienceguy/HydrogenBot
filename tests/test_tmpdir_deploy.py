"""Every dry unit's TMPDIR must be created by a StateDirectory= directive.

Root cause (ledger 191-193, 2026-12-12): the kalshi dry trader sets
Environment=TMPDIR=/var/lib/hydrogenbot/tmp/kalshi but the directory was never
created. The unit runs with ProtectSystem=strict and
ReadWritePaths=/var/lib/hydrogenbot /var/lib/superbot/mempalace, so /tmp,
/var/tmp and even the working directory are read-only for the process and the
TMPDIR is the only writable candidate for SQLite's ephemeral temp b-tree. The
critical outbox claim's UPDATE...ORDER BY...LIMIT...RETURNING needs that
b-tree (EXPLAIN QUERY PLAN says "USE TEMP B-TREE FOR ORDER BY") while
per-cycle INSERTs and a drained lane do not, so the claim failed with
SQLITE_IOERR_GETTEMPPATH (6410) about fifty times a minute for hours while
every other write in the same process succeeded.

StateDirectory= creates the path under /var/lib at unit start, owned by the
unit's User= and Group=, which makes the directory part of the unit's contract
instead of a manual step a fresh install can forget. This test makes the
contract enforceable: a template that names a TMPDIR under /var/lib without a
StateDirectory that creates it fails here, before the failure reaches a
running trader.
"""

import shlex
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
STATE = "/var/lib"

# The dry units that pin a TMPDIR (the poly unit's TMPDIR differs from the
# kalshi one, so both are checked independently).
DRY_UNIT_TEMPLATES = sorted(DEPLOY.glob("hydrogenbot-*-dry.service"))


def _code_guard_mode() -> str:
    """The mode local_db.py's _ensure_tmpdir creates, read rather than restated.

    Restating it in this test would let the two answers drift apart silently;
    reading it from the source means a change to either side fails here.
    """
    import re

    source = (REPO / "local_db.py").read_text(encoding="utf-8")
    match = re.search(r"os\.chmod\(\s*tmpdir\s*,\s*0o(\d+)\s*\)", source)
    assert match, "local_db.py's _ensure_tmpdir no longer chmods a mode"
    return match.group(1)


code_guard_mode = _code_guard_mode()


def _service_assignments(files):
    """Every Environment=/StateDirectory= assignment in each file's [Service].

    Line-oriented on purpose: a unit file and its drop-ins are section headers
    plus one assignment per line, and configparser mangles continuation lines
    and duplicate section names across concatenated files.
    """
    assignments = {}
    for path in files:
        section = ""
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
                continue
            if section != "Service" or not line or line.startswith(("#", ";")):
                continue
            key, _, value = line.partition("=")
            assignments.setdefault(key.strip(), []).append(value.strip())
    return assignments


def test_every_tmpdir_under_state_has_a_statedirectory_creating_it():
    covered = []
    for unit in DRY_UNIT_TEMPLATES:
        # The repo's convention: a directory named exactly after the unit
        # (deploy/dropins/hydrogenbot-kalshi-dry.service/), which the README
        # installs with a wildcard into the live <unit>.service.d directory.
        dropins = DEPLOY / "dropins" / unit.name
        files = [unit] + (sorted(dropins.glob("*.conf")) if dropins.is_dir() else [])
        assert files, f"{unit.name}: no unit file found"
        assignments = _service_assignments(files)

        tmpdirs = []
        for env in assignments.get("Environment", []):
            for item in shlex.split(env):
                if item.startswith("TMPDIR="):
                    tmpdirs.append(item.split("=", 1)[1])

        created = set()
        for value in assignments.get("StateDirectory", []):
            for item in shlex.split(value):
                created.add(f"{STATE}/{item.lstrip('/')}")
        modes = assignments.get("StateDirectoryMode", [])

        for tmpdir in tmpdirs:
            if tmpdir.startswith(f"{STATE}/"):
                covered.append((unit.name, tmpdir))
                assert tmpdir in created, (
                    f"{unit.name}: TMPDIR={tmpdir} is under {STATE} but no "
                    f"StateDirectory= creates it (have: {sorted(created)}) - "
                    "the 6410 SQLITE_IOERR_GETTEMPPATH failure returns the "
                    "moment the directory is missing on a fresh install"
                )
                # The mode must be named, and it must agree with the code guard
                # in local_db.py, so a fresh install and a hand-run process do
                # not each invent their own answer. Measured on systemd 255:
                # a mode given as a StateDirectory= path suffix is silently
                # ignored, and StateDirectoryMode= is the directive that works.
                assert modes, (
                    f"{unit.name}: no StateDirectoryMode= for {tmpdir}; the "
                    "code guard in local_db.py creates it 2770 and a fresh "
                    "install would silently disagree"
                )
                for mode in modes:
                    assert mode == code_guard_mode, (
                        f"{unit.name}: StateDirectoryMode={mode} disagrees with "
                        f"the code guard's {code_guard_mode} in local_db.py"
                    )
    assert covered, "no dry unit names a TMPDIR under STATE; the fixtures moved"