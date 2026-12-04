"""Determinism and sensitivity of config.config_hash().

config_hash() must be identical across processes for the same resolved
config (sorted keys, type-aware canonical serialization, hash-seed
independent set order), must change on any material change, and must
exclude values that legitimately differ between dry and live runs.
"""
import importlib
import subprocess
import sys

import pytest

import config

RUN_IMPORT = (
    "import sys; sys.argv=['trader.py'];"
    "import config; import json;"
    "config.PROBE_SET={c for c in 'cabbage'};"
    "print(json.dumps({'hash': config.config_hash(),"
    " 'set_form': sorted(repr(v) for v in config.PROBE_SET)}))"
)


def _run_import(extra_env=None):
    import os
    env = dict(os.environ)
    env.update(extra_env or {})
    out = subprocess.run(
        [sys.executable, "-c", RUN_IMPORT],
        capture_output=True, text=True, env=env, timeout=120, check=True)
    import json
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_hash_equal_in_separate_processes():
    """Same resolved config hashes equal in two fresh processes."""
    a = _run_import()
    b = _run_import()
    assert a["hash"] == b["hash"]


def test_hash_equal_under_different_hash_seeds():
    """Set-valued config must not make the hash PYTHONHASHSEED-dependent."""
    a = _run_import({"PYTHONHASHSEED": "1"})
    b = _run_import({"PYTHONHASHSEED": "2"})
    assert a["hash"] == b["hash"]


def test_hash_equal_after_importlib_reload():
    """In-process reload of config keeps the fingerprint stable."""
    before = config.config_hash()
    importlib.reload(config)
    assert config.config_hash() == before


def test_material_change_changes_hash(monkeypatch):
    """Any material value change must move the fingerprint."""
    before = config.config_hash()
    monkeypatch.setattr(config, "MIN_SKEW_CENTS", config.MIN_SKEW_CENTS + 1)
    assert config.config_hash() != before


def test_container_change_changes_hash(monkeypatch):
    """A changed list/dict setting (a trading decision) moves the hash."""
    before = config.config_hash()
    monkeypatch.setattr(config, "TARGET_SERIES", list(config.TARGET_SERIES) + ["KXTEST15M"])
    assert config.config_hash() != before


def test_hash_is_type_aware():
    """1, True and 1.0 (and list vs tuple) hash differently."""
    import hashlib

    def _h(value):
        setattr(config, "PROBE_TYPE", value)
        try:
            return config.config_hash()
        finally:
            del config.PROBE_TYPE

    seen = {_h(v) for v in (1, True, 1.0, (1, 2), [1, 2])}
    assert len(seen) == 5


def test_dry_run_excluded_from_hash(monkeypatch):
    """DRY_RUN legitimately differs dry vs live; it must not move the hash."""
    before = config.config_hash()
    monkeypatch.setattr(config, "DRY_RUN", not config.DRY_RUN)
    assert config.config_hash() == before


def test_env_override_is_material(monkeypatch):
    """An env override that resolves differently changes the hash: the
    reference pin must be refreshed when the effective environment changes."""
    import os
    monkeypatch.delenv("TARGET_SERIES", raising=False)
    base = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.argv=['trader.py']; import config;"
         "print(config.config_hash())"],
        capture_output=True, text=True, timeout=120, check=True)
    env = dict(os.environ)
    env["TARGET_SERIES"] = "KXBTC15M"
    overridden = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.argv=['trader.py']; import config;"
         "print(config.config_hash())"],
        capture_output=True, text=True, env=env, timeout=120, check=True)
    assert base.stdout.strip() != overridden.stdout.strip()