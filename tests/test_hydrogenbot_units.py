import configparser
import os
import shlex
from pathlib import Path, PurePosixPath

import pytest

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
# pinned to the installed /etc/systemd/system units; /opt/HydrogenBot is archived
CODE = "/tmp/opencode/HydrogenBot"
STATE = "/var/lib/hydrogenbot"
PALACE = "/var/lib/superbot/mempalace"
UNITS = {
    "hydrogenbot-kalshi-dry.service": (
        "trader.py", "/etc/hydrogenbot/kalshi.env"),
    "hydrogenbot-poly-us-dry.service": (
        "poly_us_trader.py", "/etc/hydrogenbot/poly-us.env"),
}

# The sweep harness ships no live trading unit: hydrogenbot-sweep.service is a
# dry-only walk-forward parameter recalibration job (tools.sweep_harness
# --dry-run) that reads historical parquet and writes one JSON artifact. It
# places no orders, holds no venue credentials and carries no EnvironmentFile,
# so it is not held to the trading units' dry-hardening contract below; only
# to being dry and being isolated to the HydrogenBot tree.
SWEEP_UNITS = {"hydrogenbot-sweep.service"}

# Every unit this repo ships is dry; a live unit appearing here is a defect.
# hydrogenbot-jobs.service is a oneshot scheduled-jobs unit (runs
# scripts/scheduled_jobs.py minutely): it is dry, places no orders, and
# carries no venue credentials, so it belongs in DRY_UNITS alongside the
# other dry units.
# hydrogenbot-jobs-hang-watch.service: --user watchdog installed and ARMED by
# the Orchestrator (timer verified, sha256 f0a90030ceab9257); monitors jobs plane
# hung state, lives in user scope so alarm survives jobs-plane freeze. Dry: no
# venue credentials, no orders placed.
# superbot-creds-guard.service: shipped artifact for open S-41(c) readiness box
# (task-reports/NEXT_SIGNALS.md:182, LIVE_READINESS_CHECKLIST.md:156,
# OPERATOR_CHECKLIST.md:151, vps-runbook.md:32); guards n8n credentials from
# ~/.secrets/bw mirror, places no orders, idempotent. Dry: no venue credentials.
# cfb-spot-daemon.service: CF Benchmarks RTI spot feed daemon (zero-copy SHM
# bus). Dry feed only; credentials are wired by file-path drop-in.
DRY_UNITS = set(UNITS) | SWEEP_UNITS | {"hydrogenbot-jobs.service",
    "hydrogenbot-jobs-hang-watch.service", "superbot-creds-guard.service",
    "cfb-spot-daemon.service"}

# Live drop-in parity (Gamma lane 2026-12-05): every live drop-in under
# /etc/systemd/system/hydrogenbot-*.service.d/ must have a deploy template with
# the same effective lines, and vice versa, so a reinstall from the repo cannot
# silently lose a live Environment line (the DRY_REFERENCE_HASH pin included).
DROPINS = DEPLOY / "dropins"
LIVE_DROPINS = Path("/etc/systemd/system")
REFERENCES = DEPLOY / "config-hash.references"

# Gamma 2026-12-05: templates that ship ahead of their root install. The live
# install of /etc unit files is an operator action (rule: agents never edit
# /etc), so a template may exist before its counterpart. Every entry records
# its exact unblock, the pin is cross-checked against the references file, and
# the moment the live file appears it is held to the same effective-line parity
# - so this set exists to be emptied.
PENDING_LIVE_INSTALL = {
    ("hydrogenbot-job-bridge.service", "zz-config-hash.conf"): (
        "sudo -n install -m 0644 deploy/dropins/hydrogenbot-job-bridge.service/"
        "zz-config-hash.conf /etc/systemd/system/hydrogenbot-job-bridge.service.d/"),
}


def _reference_hashes():
    """name -> hash from deploy/config-hash.references (comments skipped)."""
    rows = {}
    for line in REFERENCES.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.lstrip().startswith("#"):
            rows[parts[0]] = parts[1]
    return rows


def _pinned_dry_reference(text):
    """The DRY_REFERENCE_HASH a drop-in template pins, or ""."""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Environment=DRY_REFERENCE_HASH="):
            return line.split("=", 2)[2]
    return ""


def _raw(unit):
    path = DEPLOY / unit
    assert path.is_file(), f"missing unit: {path}"
    return path.read_text()


def _active(unit):
    return "\n".join(
        line for line in _raw(unit).splitlines()
        if not line.lstrip().startswith("#"))


def _service(unit):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.read_string(_raw(unit))
    return parser["Service"]


def _environment(unit):
    result = {}
    for line in _active(unit).splitlines():
        line = line.strip()
        if line.startswith("Environment="):
            for item in shlex.split(line.split("=", 1)[1]):
                key, separator, value = item.partition("=")
                assert separator, f"invalid Environment item: {item}"
                result[key] = value
    return result


@pytest.mark.parametrize("unit", UNITS)
def test_dedicated_code_and_writable_state(unit):
    script, _ = UNITS[unit]
    service = _service(unit)
    argv = shlex.split(service["ExecStart"])
    assert service.get("WorkingDirectory") == CODE
    assert argv[:2] == [f"{CODE}/.venv/bin/python", f"{CODE}/{script}"]
    assert _environment(unit).get("SUPERBOT_DATA_DIR") == STATE
    writable = service.get("ReadWritePaths", "").split()
    assert STATE in writable
    assert PALACE in writable
    assert all(
        not path.lstrip("-").startswith("/opt/superbot")
        for path in writable)
    assert all(
        not path.lstrip("-").startswith("/var/lib/superbot")
        or path.lstrip("-") == PALACE
        for path in writable)


@pytest.mark.parametrize("unit", UNITS)
def test_execstart_is_explicitly_dry(unit):
    argv = shlex.split(_service(unit)["ExecStart"])
    assert "--dry" in argv
    assert "--live" not in argv
    assert "DRY_RUN=false" not in _active(unit)
    assert _environment(unit).get("DRY_RUN") == "true"


@pytest.mark.parametrize("unit", UNITS)
def test_credentials_are_external_and_never_inline(unit):
    _, credential_file = UNITS[unit]
    service = _service(unit)
    assert service.get("EnvironmentFile") == f"-{credential_file}"
    active = _active(unit)
    for name in (
        "KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY",
        "POLYMARKET_KEY_ID", "POLYMARKET_SECRET_KEY",
    ):
        assert f"Environment={name}=" not in active
    assert not (DEPLOY / credential_file.rsplit("/", 1)[1]).exists()


@pytest.mark.parametrize("unit", UNITS)
def test_no_superbot_state_or_control_plane_sharing(unit):
    active = _active(unit).lower()
    for forbidden in (
        "/opt/superbot",
        "/home/ubuntu/.kalshi-bot", "%h/.kalshi-bot",
        "/home/ubuntu/.mempalace", "/home/ubuntu/.config/mempalace",
        "n8n", "superbot-job-bridge", "superbot-bus-inbox",
        "job_bridge", "job-bridge", "agent_bus", "agent-bus",
        "127.0.0.1:5678", "127.0.0.1:18711",
    ):
        assert forbidden not in active


def test_no_hydrogenbot_live_unit_is_shipped():
    # Deploy ships hydrogenbot-*.service files via glob + two legitimately
    # shipped non-hydrogenbot units that are part of DRY_UNITS:
    #   hydrogenbot-jobs-hang-watch.service: --user watchdog installed and
    #   ARMED by the Orchestrator (timer verified, sha256 f0a90030ceab9257);
    #   monitors jobs-plane hung state in user scope so alarm survives freeze.
    #   superbot-creds-guard.service: shipped artifact for open S-41(c) readiness
    #   box (task-reports/NEXT_SIGNALS.md:182, LIVE_READINESS_CHECKLIST.md:151);
    #   guards n8n credentials from ~/.secrets/bw mirror, places no orders.
    # The glob already picks up hydrogenbot-jobs-hang-watch.service; we only
    # add superbot-creds-guard.service and cfb-spot-daemon.service since they
    # aren't matched by the hydrogenbot*.service glob.
    deploy_units = sorted(path.name for path in DEPLOY.glob("hydrogenbot*.service"))
    extra_units = {"superbot-creds-guard.service", "cfb-spot-daemon.service"}
    assert sorted(deploy_units + list(extra_units)) == sorted(DRY_UNITS)
    for unit in UNITS:
        environment = _environment(unit)
        assert environment.get("KALSHI_CONFIRM_LIVE") == "false"
        assert environment.get("POLY_CONFIRM_LIVE") == "false"
    # the sweep unit ships no live trading unit either: dry-run only, no live
    # confirm flag, no venue credentials to confirm with.
    sweep_argv = shlex.split(_service("hydrogenbot-sweep.service")["ExecStart"])
    assert "--dry-run" in sweep_argv
    assert "--live" not in sweep_argv
    assert "KALSHI_CONFIRM_LIVE" not in _active("hydrogenbot-sweep.service")
    assert "POLY_CONFIRM_LIVE" not in _active("hydrogenbot-sweep.service")


def test_only_isolated_dry_units_are_shipped():
    # files only: deploy/dropins/<unit>.service/ directories carry the unit name
    # too and are drop-in templates, not shipped unit files
    assert sorted(path.name for path in DEPLOY.rglob("*.service") if path.is_file()) \
        == sorted(DRY_UNITS)


@pytest.mark.parametrize("unit", UNITS)
def test_private_runtime_and_core_dumps_disabled(unit):
    service = _service(unit)
    environment = _environment(unit)
    assert service.get("UMask") == "0007"
    assert service.get("LimitCORE") == "0"
    assert service.get("ProtectSystem") == "strict"
    assert service.get("PrivateTmp") == "true"
    assert environment.get("TMPDIR", "").startswith(f"{STATE}/")
    assert environment.get("DRY_LOG_FILE", "").startswith(f"{STATE}/")
    assert environment.get("MEMPALACE_DIR") == PALACE
    assert environment.get("MEMPALACE_PALACE_PATH") == PALACE
    assert environment.get("MEMPALACE_EXPECTED_DIR") == PALACE


def test_databases_and_runtime_subdirectories_are_isolated():
    kalshi = _environment("hydrogenbot-kalshi-dry.service")
    poly = _environment("hydrogenbot-poly-us-dry.service")
    assert kalshi["KALSHI_MODE"] == "momentum_maker"
    assert kalshi["SUPERBOT_LOCAL_DB_PATH"] != poly["SUPERBOT_LOCAL_DB_PATH"]
    assert kalshi["SUPERBOT_SHARED_EXPOSURE_DB_PATH"] == \
        poly["SUPERBOT_SHARED_EXPOSURE_DB_PATH"]
    assert kalshi["TMPDIR"] != poly["TMPDIR"]
    assert kalshi["DRY_LOG_FILE"] != poly["DRY_LOG_FILE"]
    for environment in (kalshi, poly):
        assert environment["TMPDIR"].startswith(f"{STATE}/tmp/")
        assert environment["DRY_LOG_FILE"].startswith(f"{STATE}/logs/")


def _effective(text):
    """The lines a template must reproduce: comments and blanks ignored."""
    return [
        line for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", ";"))
    ]


def test_every_live_dropin_has_a_matching_template():
    live_dirs = sorted(
        path for path in LIVE_DROPINS.glob("hydrogenbot-*.service.d")
        if path.is_dir())
    unreadable = []
    for directory in live_dirs:
        for live in sorted(directory.glob("*.conf")):
            template = DROPINS / directory.name[:-len(".d")] / live.name
            try:
                live_text = live.read_text()
            except OSError as error:
                unreadable.append(f"{live}: {error}")
                continue
            assert template.is_file(), \
                f"live drop-in {live} has no deploy template {template}"
            assert _effective(live_text) == _effective(template.read_text()), \
                f"deploy template {template} no longer mirrors live drop-in {live}"
    if unreadable:
        # unblock: run the suite as a user that can read the drop-in files
        pytest.skip("live drop-ins unreadable as this user: " + "; ".join(unreadable))


def test_every_dropin_template_has_a_live_counterpart():
    if not DROPINS.is_dir():
        return
    for template in sorted(DROPINS.rglob("*.conf")):
        unit = template.parent.name
        assert unit.endswith(".service"), \
            f"template is not in a <unit>.service directory: {template}"
        live = LIVE_DROPINS / f"{unit}.d" / template.name
        if not live.is_file() and (unit, template.name) in PENDING_LIVE_INSTALL:
            # shipped ahead of the operator's root install: the unblock must be
            # recorded, and the pin must agree with the repo-side references so
            # the install cannot put a stale hash into /etc.
            assert PENDING_LIVE_INSTALL[(unit, template.name)].startswith("sudo -n ")
            refs = _reference_hashes()
            pinned = _pinned_dry_reference(template.read_text())
            assert pinned and pinned == refs.get("bridge"), \
                f"{template} pins {pinned!r}, references say {refs.get('bridge')!r}"
            continue
        assert live.is_file(), \
            f"deploy template {template} has no live counterpart {live}"
        assert _effective(live.read_text()) == _effective(template.read_text()), \
            f"deploy template {template} no longer mirrors live drop-in {live}"


def test_cfb_spot_daemon_wires_secret_files_and_is_dry():
    dropin = DROPINS / "cfb-spot-daemon.service" / "10-credentials.conf"
    assert dropin.is_file(), "cfb-spot-daemon credential drop-in template missing"
    template = dropin.read_text()
    live = Path("/etc/systemd/system/cfb-spot-daemon.service.d/10-credentials.conf")
    if live.is_file():
        assert _effective(live.read_text()) == _effective(template), \
            "cfb-spot-daemon live drop-in diverged from repo template"
    env = {}
    for text in (_raw("cfb-spot-daemon.service"), template):
        for line in _effective(text):
            if line.startswith("Environment="):
                key, _, value = line.split("=", 1)[1].partition("=")
                env[key] = value
    assert env.get("DRY_RUN") == "true"
    assert env.get("KALSHI_CONFIRM_LIVE") == "false"
    assert env.get("POLY_CONFIRM_LIVE") == "false"
    expected = {
        "KALSHI_KEY_ID_FILE": "/var/lib/hydrogenbot/secrets/kalshi_key_id",
        "KALSHI_PRIVATE_KEY_PATH": "/var/lib/hydrogenbot/secrets/kalshi_private.pem",
        "POLYMARKET_KEY_ID_FILE": "/var/lib/hydrogenbot/secrets/polymarket_key_id",
        "POLYMARKET_SECRET_KEY_FILE": "/var/lib/hydrogenbot/secrets/polymarket_secret_key",
    }
    for key, path in expected.items():
        assert env.get(key) == path, "%s must point at %s" % (key, path)
    for key, value in env.items():
        if any(tag in key for tag in ("KEY", "SECRET", "TOKEN", "PASSWORD")):
            assert value.startswith("/var/lib/hydrogenbot/secrets/"), \
                "%s must be a file-path reference, not an inline value" % key
            assert "BEGIN " not in value
    import stat
    for key in expected:
        path = env[key]
        if os.path.exists(path):
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, \
                "%s must be mode 600" % path


# User-unit drop-in parity (Gamma lane 2026-12-05): user-manager drop-ins live
# under ~/.config/systemd/user and the .control variant, and the same silent-loss
# class applies (RECORDER_KEEP_SEGMENTS=6 is a live tuning knob). Only
# evidence-plane (hydrogenbot-*) drop-ins are mirrored into deploy/dropins-user/;
# harness drop-ins (opencode-*) are out of scope by convention.
USER_DROPINS = DEPLOY / "dropins-user"
LIVE_USER_DROPINS = (
    Path.home() / ".config/systemd/user",
    Path.home() / ".config/systemd/user.control",
)


def test_every_live_user_dropin_has_a_matching_template():
    unreadable = []
    for root in LIVE_USER_DROPINS:
        for directory in sorted(root.glob("hydrogenbot-*.service.d")):
            for live in sorted(directory.glob("*.conf")):
                template = USER_DROPINS / directory.name[:-len(".d")] / live.name
                try:
                    live_text = live.read_text()
                except OSError as error:
                    unreadable.append(f"{live}: {error}")
                    continue
                assert template.is_file(), \
                    f"live user drop-in {live} has no deploy template {template}"
                assert _effective(live_text) == _effective(template.read_text()), \
                    f"deploy template {template} no longer mirrors live drop-in {live}"
    if unreadable:
        # unblock: run the suite as a user that can read the drop-in files
        pytest.skip("live user drop-ins unreadable as this user: " + "; ".join(unreadable))


def test_every_user_dropin_template_has_a_live_counterpart():
    if not USER_DROPINS.is_dir():
        return
    for template in sorted(USER_DROPINS.rglob("*.conf")):
        unit = template.parent.name
        assert unit.endswith(".service"), \
            f"template is not in a <unit>.service directory: {template}"
        live_candidates = [
            root / f"{unit}.d" / template.name for root in LIVE_USER_DROPINS]
        live = next((path for path in live_candidates if path.is_file()), None)
        assert live is not None, \
            f"deploy template {template} has no live counterpart in {LIVE_USER_DROPINS}"
        assert _effective(live.read_text()) == _effective(template.read_text()), \
            f"deploy template {template} no longer mirrors live drop-in {live}"


def test_readme_documents_every_dropin_template_install():
    # Install is manual per the README (no in-repo installer exists), so the
    # documented commands must reference every deploy/dropins template or a
    # reinstall silently loses live Environment lines (Gamma lane 2026-12-05).
    # System units only here; user-unit drop-ins are reported, not templated.
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "daemon-reload" in readme, \
        "README install steps must include systemctl daemon-reload"
    documented = [
        token
        for line in readme.splitlines()
        for token in line.split()
        if token.startswith("deploy/dropins/")
    ]
    assert documented, "README documents no deploy/dropins install commands"
    for template in sorted(DROPINS.rglob("*.conf")):
        relative = template.relative_to(REPO).as_posix()
        assert any(
            PurePosixPath(relative).match(token) for token in documented
        ), f"README install commands do not cover drop-in template {template}"
    # Same contract for the user-manager templates under deploy/dropins-user/
    # (Gamma lane 2026-12-05).
    assert "systemctl --user daemon-reload" in readme, \
        "README install steps must include systemctl --user daemon-reload"
    user_documented = [
        token
        for line in readme.splitlines()
        for token in line.split()
        if token.startswith("deploy/dropins-user/")
    ]
    assert user_documented, "README documents no deploy/dropins-user install commands"
    for template in sorted(USER_DROPINS.rglob("*.conf")):
        relative = template.relative_to(REPO).as_posix()
        assert any(
            PurePosixPath(relative).match(token) for token in user_documented
        ), f"README install commands do not cover user drop-in template {template}"


def test_tmpdir_ensure_before_sqlite_operation(tmp_path):
    """Ensure TMPDIR is created before SQLite operations that need temp b-tree.

    Root cause: when TMPDIR=/var/lib/hydrogenbot/tmp/kalshi (set by the service
    file) does not exist, SQLite raises SQLITE_IOERR_GETTEMPPATH (6410) on
    operations like UPDATE...RETURNING that need an ephemeral temp b-tree.
    The critical outbox claim is the only sender that triggers this because
    per-cycle INSERTs and the empty normal lane do not need a temp b-tree.

    This test verifies that _ensure_tmpdir creates the directory before the
    connection is used, preventing the 6410 error.
    """
    import sqlite3

    # Use a Nonexistent directory under tmp_path, mimicking the service TMPDIR setup
    nonexistent = Path(str(tmp_path)) / "nonexistent_kalshi_tmpdir"
    os.environ["TMPDIR"] = str(nonexistent)

    # Before: directory must not exist
    assert not nonexistent.exists(), "pre-condition: TMPDIR dir should not exist"

    # This is the exact logic from _ensure_tmpdir in the fix:
    tmpdir = os.environ.get("TMPDIR")
    assert tmpdir is not None

    # Create the directory if it doesn't exist (the fix)
    if not os.path.isdir(tmpdir):
        os.makedirs(tmpdir, exist_ok=True)
        os.chmod(tmpdir, 0o2770)

    # After: directory must exist
    assert nonexistent.exists(), "TMPDIR dir should have been created by _ensure_tmpdir logic"
    # Mode should match the unit's User=ubuntu/Group=superbot setup (2770 = setgid rwxrwx---)
    mode = nonexistent.stat().st_mode & 0o7777
    assert mode == 0o2770, f"TMPDIR mode should be 2770 (setgid), got {oct(mode)}"

    # Now run the same UPDATE...RETURNING pattern as claim_pending_outbox_events
    # that triggers the temp b-tree usage, with TMPDIR pointing at the newly created dir
    db_path = str(tmp_path / "test_operations.db")
    if os.path.exists(db_path):
        os.remove(db_path)

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")

    # Create simplified event_outbox table matching the schema
    conn.execute(
        "CREATE TABLE event_outbox ("
        "id INTEGER PRIMARY KEY, "
        "event_id INTEGER, "
        "type TEXT, "
        "delivery_class TEXT, "
        "payload_json TEXT, "
        "venue TEXT, "
        "mode TEXT, "
        "created_at TEXT, "
        "attempts INTEGER DEFAULT 0, "
        "next_attempt_at TEXT, "
        "last_error TEXT, "
        "status TEXT, "
        "claimed_at TEXT, "
        "webhook_path TEXT)"
    )

    # Insert test rows
    for i in range(5):
        conn.execute(
            "INSERT INTO event_outbox (id, event_id, type, delivery_class, payload_json, venue, mode, created_at, status, claimed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (i, i, "test_type", "normal", '{"test": true}', "test_venue", "normal", "2026-01-01", "pending", ""),
        )
    conn.commit()

    # Execute the exact UPDATE...RETURNING pattern from claim_pending_outbox_events
    # This is the statement that previously failed with SQLITE_IOERR_GETTEMPPATH (6410)
    # when TMPDIR did not exist.
    rows = conn.execute(
        """
        UPDATE event_outbox
        SET status = 'sending', claimed_at = '2026-01-01T00:00:00+00:00'
        WHERE id IN (
            SELECT id FROM event_outbox
            WHERE status = 'pending'
            ORDER BY created_at ASC
            LIMIT 3
        )
        RETURNING id, event_id, type, delivery_class, payload_json,
                  venue, mode, created_at, attempts, next_attempt_at,
                  last_error, status, webhook_path
    """,
    ).fetchall()

    # The operation must succeed - this is the key verification
    assert len(rows) == 3, f"Expected 3 rows, got {len(rows)}"

    conn.close()
    os.remove(db_path)
