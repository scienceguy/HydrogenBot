"""The poly US trader's log handler must rotate (B16 parity with trader.py).

The live dry unit's /var/lib/hydrogenbot/poly_us/poly_us_dry.log reached
199 MB with NO cap (gamma hygiene sweep, 2026-12-05): poly_us_trader.py used
a plain FileHandler while trader.py has used a RotatingFileHandler since B16.
A subprocess import is used for the same reason as the B16 test - pytest
replaces the root logger's handlers during capture, so in-process
introspection sees pytest's handler, not the bot's.
"""
import subprocess
import sys
import os
from pathlib import Path

import config


def test_poly_log_handler_is_rotating_with_the_config_caps(tmp_path):
    env = dict(os.environ)
    # Anchor the data dir so the subprocess never touches the live log.
    env["SUPERBOT_DATA_DIR"] = str(tmp_path)
    code = (
        "import sys, logging;"
        "import config, poly_us_trader as p;"
        "p._configure_logging();"
        "hs=[h for h in logging.getLogger().handlers"
        "      if isinstance(h, logging.FileHandler)];"
        "print(len(hs), type(hs[0]).__name__, hs[0].maxBytes,"
        " hs[0].backupCount, hs[0].baseFilename)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, env=env, cwd=os.getcwd())
    assert out.returncode == 0, out.stderr
    n, name, max_bytes, backup, path = out.stdout.strip().split()
    # exactly one file handler, and it is the rotating one with the caps
    assert n == "1", out.stdout
    assert name == "RotatingFileHandler", out.stdout
    assert int(max_bytes) == config.LOG_MAX_BYTES
    assert int(backup) == config.LOG_BACKUP_COUNT
    assert path == str(tmp_path / "poly_us" / "poly_us_dry.log"), path


def test_source_attaches_the_rotating_handler_not_a_plain_filehandler():
    """Read the source straight from the file: the logging setup must
    construct a RotatingFileHandler for POLY_US_LOG_FILE with the config
    caps. This is the assertion that fails on the pre-fix code (a plain
    FileHandler with no caps)."""
    src = Path("poly_us_trader.py").read_text()
    body = src.split("def _configure_logging(", 1)[1].split("def main(", 1)[0]
    assert "logging.handlers.RotatingFileHandler(" in body
    assert "POLY_US_LOG_FILE" in body
    assert "config.LOG_MAX_BYTES" in body
    assert "config.LOG_BACKUP_COUNT" in body
    assert "logging.FileHandler(POLY_US_LOG_FILE" not in src