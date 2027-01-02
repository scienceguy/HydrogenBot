#!/usr/bin/env python3
"""Gap113-06 deep edge audit: scripts/subagent_compaction_budget.py.

Extends tests/test_gap109_20_gap109_subagent_compaction_budget_gap109_audit.py
(third pass) with edges that file leaves open. Filled gaps:

G1 compute_per_child_budget (new edges)
  - ZRAM-only partial override exact (GAP109-20 covered HOST-only only):
    8192+100 -> 8292/6633/276/72351744
  - huge negative resources exact: -1e9/0 -> -800000000 usable,
    floor // -> -33333334/child, -8738133508096 tokens (no clamping)
  - lenient env parses silently accepted (int() leniency, no validation):
    ' 8192 ', '8192\\n', '+8192', '8_192', '-0' -> parsed
  - strict rejections distinct from GAP109-20's strings: '0x1000', '1e3',
    'None' -> ValueError
  - no cross-call caching: env change between calls is honored

G2 propose_config_patch (new edges)
  - non-finite budget VALUES (GAP109-20 only covered non-finite ENV
    strings): per_child_tokens=nan -> ValueError; +-inf -> OverflowError
  - type crashes: str/bytes/list/None/Path tokens -> TypeError
  - silent numeric coercion: float tokens accepted (1000.9 -> 750/600,
    1.6 -> 1/0, 1000.5 -> 750/600); bool tokens accepted (True/False -> 0/0)
  - ORDERING DEFECT characterization: budget['compaction_threshold_pct'] /
    budget['prune_threshold_pct'] are IGNORED - module constants
    (0.75/0.60) always win, even with custom pct keys present; the
    rationale text also hardcodes 75%/60%
  - KeyError on ANY missing budget key, including prose-only keys
    (total_ram_mb/total_zram_mb/usable_mb/per_child_mb) - GAP109-20 only
    tested missing per_child_tokens
  - no in-place clamping: input budget dict is not mutated
  - threshold-ordering collapse at tiny magnitudes: tokens=2 -> both
    thresholds 1 (compaction == prune); tokens=3 -> distinct (2, 1)
  - negative-token threshold INVERSION: tokens=-3 -> (-2, -1), i.e.
    prune threshold > compaction threshold (inverted ordering)
  - rationale embeds raw reprs: '1000.5 tokens', '-5MB', bool
    'True tokens'/'TrueMB', '-1001 tokens'/'-750 tokens'/'-600 tokens'

G3 analyze (new edges)
  - invalid env propagates ValueError through the full pipeline (not
    just main(), which GAP109-20 covered for its own sentinel)
  - analyze() reflects env changes between calls (no stale state)

G4 CLI end-to-end (new edge)
  - subprocess run of the script itself: exit 0, stdout parses as JSON,
    dry_run True, max_children 24; HOST_RAM_MB=100/ZRAM_MB=0 -> 3MB/child,
    786432 tokens (the real __main__ path, not a monkeypatched main)

Deliberately out of scope: writing opencode.json/config (the module never
does), real host RAM/ZRAM detection (env only), performance, and unicode
digit env parsing (ASCII-only repo). Pure/mocked fixtures; subprocess runs
only this local script with a controlled env. No live network, keys, or
services. DRY-only. ASCII only.
"""

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.subagent_compaction_budget as scb

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "subagent_compaction_budget.py"


def _budget(tokens, mb=1, ram=8192, zram=4096, usable=9830, pct=None):
    d = {
        "total_ram_mb": ram,
        "total_zram_mb": zram,
        "available_mb": ram + zram,
        "usable_mb": usable,
        "per_child_mb": mb,
        "per_child_tokens": tokens,
    }
    if pct is not None:
        d["compaction_threshold_pct"], d["prune_threshold_pct"] = pct
    return d


def _set_env(monkeypatch, ram, zram):
    if ram is None:
        monkeypatch.delenv("HOST_RAM_MB", raising=False)
    else:
        monkeypatch.setenv("HOST_RAM_MB", ram)
    if zram is None:
        monkeypatch.delenv("ZRAM_MB", raising=False)
    else:
        monkeypatch.setenv("ZRAM_MB", zram)


# ---------------------------------------------------------------------------
# G1 - compute_per_child_budget: new edges
# ---------------------------------------------------------------------------

def test_compute_zram_only_override_exact(monkeypatch):
    """GAP109-20 covered HOST-only; this pins the ZRAM-only partial."""
    _set_env(monkeypatch, "8192", "100")
    b = scb.compute_per_child_budget()
    assert (b["available_mb"], b["usable_mb"], b["per_child_mb"],
            b["per_child_tokens"]) == (8292, 6633, 276, 72_351_744)


def test_compute_huge_negative_exact(monkeypatch):
    """No clamping: floor division drives per_child further negative."""
    _set_env(monkeypatch, "-1000000000", "0")
    b = scb.compute_per_child_budget()
    assert b["available_mb"] == -1_000_000_000
    assert b["usable_mb"] == -800_000_000        # int(-8e8) exact here
    assert b["per_child_mb"] == -33_333_334      # floor(-800000000/24)
    assert b["per_child_tokens"] == -8_738_133_508_096


@pytest.mark.parametrize("raw", [" 8192 ", "8192\n", "+8192", "8_192", "-0"])
def test_compute_env_lenient_parses_silently_accepted(monkeypatch, raw):
    """int() leniency: whitespace/sign/underscores accepted unvalidated."""
    _set_env(monkeypatch, raw, "0")
    b = scb.compute_per_child_budget()
    assert b["total_ram_mb"] == (0 if raw == "-0" else 8192)


@pytest.mark.parametrize("raw", ["0x1000", "1e3", "None"])
def test_compute_env_strict_rejects_value_error(monkeypatch, raw):
    _set_env(monkeypatch, raw, "0")
    with pytest.raises(ValueError):
        scb.compute_per_child_budget()


def test_compute_no_caching_across_calls(monkeypatch):
    """Env is re-read per call; no stale module state."""
    _set_env(monkeypatch, "100", "0")
    assert scb.compute_per_child_budget()["per_child_mb"] == 3  # 80 // 24
    _set_env(monkeypatch, "4096", "0")
    assert scb.compute_per_child_budget()["per_child_mb"] == 136


# ---------------------------------------------------------------------------
# G2 - propose_config_patch: new edges
# ---------------------------------------------------------------------------

def test_propose_nan_tokens_raises_value_error():
    """Non-finite dict VALUES (GAP109-20 covered only non-finite env strings)."""
    with pytest.raises(ValueError):
        scb.propose_config_patch(_budget(float("nan")))


@pytest.mark.parametrize("tok", [float("inf"), float("-inf")])
def test_propose_infinite_tokens_raise_overflow_error(tok):
    with pytest.raises(OverflowError):
        scb.propose_config_patch(_budget(tok))


@pytest.mark.parametrize("tok", ["1000", b"1000", ["1000"], None, Path("1000")])
def test_propose_type_crashes_raise_type_error(tok):
    with pytest.raises(TypeError):
        scb.propose_config_patch(_budget(tok))


@pytest.mark.parametrize("tok,compaction,prune", [
    (1000.9, 750, 600),
    (1000.5, 750, 600),
    (1.6, 1, 0),
])
def test_propose_float_tokens_accepted_silently(tok, compaction, prune):
    """No type validation: floats flow into int(tok * pct) unvalidated."""
    c = scb.propose_config_patch(_budget(tok))["compaction"]
    assert c["context_threshold_tokens"] == compaction
    assert c["prune_threshold_tokens"] == prune


@pytest.mark.parametrize("tok", [True, False])
def test_propose_bool_tokens_accepted_silently(tok):
    c = scb.propose_config_patch(_budget(tok))["compaction"]
    assert c["context_threshold_tokens"] == 0
    assert c["prune_threshold_tokens"] == 0


def test_propose_budget_pct_keys_ignored_defect():
    """ORDERING DEFECT: budget's threshold pct keys are dead data - the
    module constants always win, and the rationale hardcodes 75%/60%."""
    custom = _budget(1000, pct=(0.99, 0.01))
    c = scb.propose_config_patch(custom)["compaction"]
    assert c["context_threshold_tokens"] == 750   # int(1000 * 0.75), not 990
    assert c["prune_threshold_tokens"] == 600     # int(1000 * 0.60), not 10
    patch = scb.propose_config_patch(custom)
    assert "75%" in patch["rationale"] and "60%" in patch["rationale"]
    # Same result with no pct keys at all: they are read from nowhere.
    bare = _budget(1000)
    assert "compaction_threshold_pct" not in bare
    c2 = scb.propose_config_patch(bare)["compaction"]
    assert (c2["context_threshold_tokens"], c2["prune_threshold_tokens"]) == (750, 600)


@pytest.mark.parametrize("key", [
    "total_ram_mb", "total_zram_mb", "usable_mb", "per_child_mb",
])
def test_propose_missing_prose_keys_raise_key_error(key):
    """Any missing key breaks the rationale f-string, not just tokens."""
    budget = _budget(1000)
    del budget[key]
    with pytest.raises(KeyError):
        scb.propose_config_patch(budget)


def test_propose_does_not_mutate_input_budget():
    budget = _budget(1000)
    before = copy.deepcopy(budget)
    scb.propose_config_patch(budget)
    assert budget == before


@pytest.mark.parametrize("tokens,compaction,prune", [
    (1, 0, 0),
    (2, 1, 1),    # collapse: compaction == prune
    (3, 2, 1),    # distinct ordering starts here
])
def test_propose_threshold_ordering_collapse_at_tiny(tokens, compaction, prune):
    c = scb.propose_config_patch(_budget(tokens))["compaction"]
    assert (c["context_threshold_tokens"], c["prune_threshold_tokens"]) == (
        compaction, prune)


@pytest.mark.parametrize("tokens,compaction,prune", [
    (-2, -1, -1),   # collapse holds for negatives too
    (-3, -2, -1),   # INVERTED: prune threshold > compaction threshold
    (-1001, -750, -600),
])
def test_propose_negative_threshold_inversion(tokens, compaction, prune):
    """For negative tokens the ordering flips: prune would trigger AFTER
    compaction. Characterization of the unclamped int(tok * pct) path."""
    c = scb.propose_config_patch(_budget(tokens))["compaction"]
    assert (c["context_threshold_tokens"], c["prune_threshold_tokens"]) == (
        compaction, prune)
    if tokens < -2:
        assert c["context_threshold_tokens"] < c["prune_threshold_tokens"]


def test_propose_rationale_embeds_raw_float_and_negative_mb():
    r = scb.propose_config_patch(_budget(1000.5, mb=-5))["rationale"]
    assert "1000.5 tokens" in r
    assert "-5MB" in r


def test_propose_rationale_embeds_bool_repr():
    r = scb.propose_config_patch(_budget(True, mb=True))["rationale"]
    assert "True tokens" in r
    assert "TrueMB" in r


def test_propose_rationale_embeds_negative_tokens():
    r = scb.propose_config_patch(_budget(-1001, mb=-409))["rationale"]
    assert "-1001 tokens" in r
    assert "-750 tokens" in r
    assert "-600 tokens" in r


# ---------------------------------------------------------------------------
# G3 - analyze: new edges
# ---------------------------------------------------------------------------

def test_analyze_propagates_env_value_error(monkeypatch):
    _set_env(monkeypatch, "bogus", "0")
    with pytest.raises(ValueError):
        scb.analyze()


def test_analyze_reflects_env_change_no_stale_state(monkeypatch):
    _set_env(monkeypatch, "100", "0")
    first = scb.analyze()
    _set_env(monkeypatch, "4096", "0")
    second = scb.analyze()
    assert first["budget"]["per_child_mb"] == 3
    assert second["budget"]["per_child_mb"] == 136
    assert first["budget"] is not second["budget"]


# ---------------------------------------------------------------------------
# G4 - CLI subprocess end-to-end (real __main__ path)
# ---------------------------------------------------------------------------

def _child_env(monkeypatch, ram=None, zram=None):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    env = dict(os.environ)
    env.pop("HOST_RAM_MB", None)
    env.pop("ZRAM_MB", None)
    if ram is not None:
        env["HOST_RAM_MB"] = ram
    if zram is not None:
        env["ZRAM_MB"] = zram
    return env


def test_cli_subprocess_default_exit0_parses(monkeypatch):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True, text=True, timeout=60,
        env=_child_env(monkeypatch), cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["dry_run"] is True
    assert data["budget"]["per_child_mb"] == 409
    c = data["proposed_patch"]["compaction"]
    assert c["max_children"] == 24
    assert c["context_threshold_tokens"] == 80_412_672
    assert c["prune_threshold_tokens"] == 64_330_137


def test_cli_subprocess_env_override(monkeypatch):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True, text=True, timeout=60,
        env=_child_env(monkeypatch, ram="100", zram="0"), cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["budget"]["per_child_mb"] == 3
    assert data["budget"]["per_child_tokens"] == 786_432
    assert "3MB (786432 tokens)" in data["proposed_patch"]["rationale"]
