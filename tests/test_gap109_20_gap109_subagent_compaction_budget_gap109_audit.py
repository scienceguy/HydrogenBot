#!/usr/bin/env python3
"""Gap109-20 third-pass edge audit: scripts/subagent_compaction_budget.py.

No existing suite references this module (grep over tests/, tools/, scripts/
returns nothing), so this file pins the edges those leave open (EP/BVA/
error-guessing; empty/null, huge/tiny/negative, off-by-one, non-finite) and
lists what is deliberately out of scope.

G1 compute_per_child_budget
  - defaults: 8192+4096=12288 available, int(0.80)=9830 usable, 9830//24=409
    per child, 409*1024*1024//4=107216896 tokens; exact key set/types
  - both env overrides (4096/1024 -> 5120/4096/170/44564480)
  - partial override (HOST only 100, ZRAM default 4096 -> 4196/3356/139/36438016)
  - zero resources -> all zeros; tiny 1/0 -> usable 0/per_child 0
  - BVA 29/0 -> usable 23/per_child 0 vs 30/0 -> usable 24/per_child 1
  - huge 1e9/1e9 exact (1.6e9 usable, 66666666/child, 17476266491904 tokens)
  - negative resources: no validation, int() truncation then floor // (-4 for
    -80 usable), negative tokens; documented current behavior
  - invalid/non-finite env strings ("", "nan", "inf", "8192.5") -> ValueError
G2 propose_config_patch
  - int() truncation: 1000->750/600, 1001->750/600, 999->749/599, 1->0/0
  - structure: compaction auto/prune True, thresholds, max_children 24;
    rationale contains per-child MB/tokens, 75%/60%, host RAM/ZRAM/usable
  - zero budget -> 0/0 thresholds
  - negative tokens truncate toward zero: -1001 -> -750/-600 (int, not floor)
  - missing per_child_tokens -> KeyError
G3 analyze
  - wiring: calls compute then propose with the budget, returns
    {"budget":..., "proposed_patch":..., "dry_run": True} (monkeypatched sentinels)
  - end-to-end: proposed thresholds == int(tokens*0.75/0.60), dry_run True
G4 main
  - prints analyze() JSON and returns 0 (monkeypatched analyze sentinel)
  - propagates analyze exceptions (no try/except guard)
  - real default output parses and has dry_run True / budget keys

Deliberately out of scope: writing opencode.json/config (the module never does),
real host RAM/ZRAM detection (env only), and performance.

Pure/mocked fixtures; no live network, keys, or services. DRY-only. ASCII only.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.subagent_compaction_budget as scb


def _budget(tokens, mb=0, ram=0, zram=0, usable=0):
    return {
        "total_ram_mb": ram,
        "total_zram_mb": zram,
        "available_mb": ram + zram,
        "usable_mb": usable,
        "per_child_mb": mb,
        "per_child_tokens": tokens,
        "compaction_threshold_pct": 0.75,
        "prune_threshold_pct": 0.60,
    }


# ---------------------------------------------------------------------------
# G1 - compute_per_child_budget
# ---------------------------------------------------------------------------

def test_compute_defaults_exact_arithmetic(monkeypatch):
    monkeypatch.delenv("HOST_RAM_MB", raising=False)
    monkeypatch.delenv("ZRAM_MB", raising=False)
    b = scb.compute_per_child_budget()
    assert set(b) == {
        "total_ram_mb", "total_zram_mb", "available_mb", "usable_mb",
        "per_child_mb", "per_child_tokens",
        "compaction_threshold_pct", "prune_threshold_pct",
    }
    assert b["total_ram_mb"] == 8192
    assert b["total_zram_mb"] == 4096
    assert b["available_mb"] == 12288
    assert b["usable_mb"] == 9830                  # int(12288*0.80) truncates
    assert b["per_child_mb"] == 409                # 9830 // 24
    assert b["per_child_tokens"] == 107216896       # 409*1024*1024//4
    assert b["compaction_threshold_pct"] == 0.75
    assert b["prune_threshold_pct"] == 0.60
    assert all(isinstance(b[k], int) for k in (
        "total_ram_mb", "total_zram_mb", "available_mb", "usable_mb",
        "per_child_mb", "per_child_tokens",
    ))


def test_compute_env_overrides_both(monkeypatch):
    monkeypatch.setenv("HOST_RAM_MB", "4096")
    monkeypatch.setenv("ZRAM_MB", "1024")
    b = scb.compute_per_child_budget()
    assert (b["available_mb"], b["usable_mb"], b["per_child_mb"],
            b["per_child_tokens"]) == (5120, 4096, 170, 44564480)


def test_compute_partial_env_override_uses_zram_default(monkeypatch):
    monkeypatch.setenv("HOST_RAM_MB", "100")
    monkeypatch.delenv("ZRAM_MB", raising=False)
    b = scb.compute_per_child_budget()
    assert (b["available_mb"], b["usable_mb"], b["per_child_mb"],
            b["per_child_tokens"]) == (4196, 3356, 139, 36438016)


def test_compute_zero_and_tiny_resources(monkeypatch):
    monkeypatch.setenv("HOST_RAM_MB", "0")
    monkeypatch.setenv("ZRAM_MB", "0")
    b = scb.compute_per_child_budget()
    assert (b["available_mb"], b["usable_mb"], b["per_child_mb"],
            b["per_child_tokens"]) == (0, 0, 0, 0)
    monkeypatch.setenv("HOST_RAM_MB", "1")
    monkeypatch.setenv("ZRAM_MB", "0")
    b2 = scb.compute_per_child_budget()
    assert (b2["available_mb"], b2["usable_mb"], b2["per_child_mb"],
            b2["per_child_tokens"]) == (1, 0, 0, 0)


def test_compute_29_vs_30_boundary(monkeypatch):
    monkeypatch.setenv("HOST_RAM_MB", "29")
    monkeypatch.setenv("ZRAM_MB", "0")
    b = scb.compute_per_child_budget()
    assert (b["usable_mb"], b["per_child_mb"]) == (23, 0)   # 23 < 24
    monkeypatch.setenv("HOST_RAM_MB", "30")
    b2 = scb.compute_per_child_budget()
    assert (b2["usable_mb"], b2["per_child_mb"]) == (24, 1)  # 24 // 24


def test_compute_huge_resources_exact(monkeypatch):
    monkeypatch.setenv("HOST_RAM_MB", str(10 ** 9))
    monkeypatch.setenv("ZRAM_MB", str(10 ** 9))
    b = scb.compute_per_child_budget()
    assert b["available_mb"] == 2_000_000_000
    assert b["usable_mb"] == 1_600_000_000
    assert b["per_child_mb"] == 66_666_666
    assert b["per_child_tokens"] == 17_476_266_491_904


def test_compute_negative_resources_current_behavior(monkeypatch):
    """No validation: int() truncation then floor //, so negative budgets."""
    monkeypatch.setenv("HOST_RAM_MB", "-100")
    monkeypatch.setenv("ZRAM_MB", "0")
    b = scb.compute_per_child_budget()
    assert b["available_mb"] == -100
    assert b["usable_mb"] == -80             # int(-80.0)
    assert b["per_child_mb"] == -4           # floor(-80/24) = -4
    assert b["per_child_tokens"] == -1_048_576


@pytest.mark.parametrize("raw", ["", "nan", "inf", "8192.5"])
def test_compute_invalid_env_strings_raise_value_error(monkeypatch, raw):
    monkeypatch.setenv("HOST_RAM_MB", raw)
    monkeypatch.delenv("ZRAM_MB", raising=False)
    with pytest.raises(ValueError):
        scb.compute_per_child_budget()


# ---------------------------------------------------------------------------
# G2 - propose_config_patch
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tokens,compaction,prune", [
    (1000, 750, 600),
    (1001, 750, 600),
    (999, 749, 599),
    (1, 0, 0),
])
def test_propose_thresholds_truncate(tokens, compaction, prune):
    patch = scb.propose_config_patch(_budget(tokens))
    c = patch["compaction"]
    assert c["context_threshold_tokens"] == compaction
    assert c["prune_threshold_tokens"] == prune
    assert c["max_children"] == 24
    assert c["auto"] is True and c["prune"] is True


def test_propose_structure_and_rationale():
    budget = _budget(107216896, mb=409, ram=8192, zram=4096, usable=9830)
    patch = scb.propose_config_patch(budget)
    assert set(patch) == {"compaction", "rationale"}
    c = patch["compaction"]
    assert c["context_threshold_tokens"] == 80_412_672
    assert c["prune_threshold_tokens"] == 64_330_137
    r = patch["rationale"]
    for needle in ("409MB", "107216896 tokens", "80412672 tokens",
                   "64330137 tokens", "75%", "60%", "8192MB RAM",
                   "4096MB ZRAM", "9830MB usable"):
        assert needle in r


def test_propose_zero_budget():
    patch = scb.propose_config_patch(_budget(0, mb=0, ram=0, zram=0, usable=0))
    c = patch["compaction"]
    assert c["context_threshold_tokens"] == 0
    assert c["prune_threshold_tokens"] == 0
    assert c["max_children"] == 24
    assert "0 tokens" in patch["rationale"]


def test_propose_negative_tokens_truncate_toward_zero():
    """int() truncates toward zero: -750.75 -> -750, not floor -751."""
    patch = scb.propose_config_patch(_budget(-1001))
    c = patch["compaction"]
    assert c["context_threshold_tokens"] == -750
    assert c["prune_threshold_tokens"] == -600


def test_propose_missing_key_raises_key_error():
    budget = _budget(1000)
    del budget["per_child_tokens"]
    with pytest.raises(KeyError):
        scb.propose_config_patch(budget)


# ---------------------------------------------------------------------------
# G3 - analyze
# ---------------------------------------------------------------------------

def test_analyze_wires_compute_then_propose(monkeypatch):
    budget = _budget(1000, mb=100, ram=1000, zram=2000, usable=2400)
    patch = {"compaction": {"context_threshold_tokens": 750}, "rationale": "x"}
    calls = []

    def fake_compute():
        calls.append("compute")
        return budget

    def fake_propose(b):
        calls.append(("propose", b))
        return patch

    monkeypatch.setattr(scb, "compute_per_child_budget", fake_compute)
    monkeypatch.setattr(scb, "propose_config_patch", fake_propose)
    out = scb.analyze()
    assert out == {"budget": budget, "proposed_patch": patch, "dry_run": True}
    assert calls == ["compute", ("propose", budget)]


def test_analyze_end_to_end_consistency(monkeypatch):
    monkeypatch.delenv("HOST_RAM_MB", raising=False)
    monkeypatch.delenv("ZRAM_MB", raising=False)
    out = scb.analyze()
    budget = out["budget"]
    c = out["proposed_patch"]["compaction"]
    assert out["dry_run"] is True
    assert c["context_threshold_tokens"] == int(budget["per_child_tokens"] * 0.75)
    assert c["prune_threshold_tokens"] == int(budget["per_child_tokens"] * 0.60)
    assert c["max_children"] == scb.MAX_CHILDREN
    assert budget["per_child_mb"] == scb.compute_per_child_budget()["per_child_mb"]


# ---------------------------------------------------------------------------
# G4 - main
# ---------------------------------------------------------------------------

def test_main_prints_analyze_json_and_returns_zero(monkeypatch, capsys):
    sentinel = {"budget": {"per_child_mb": 7},
                "proposed_patch": {"compaction": {}},
                "dry_run": True}
    monkeypatch.setattr(scb, "analyze", lambda: sentinel)
    assert scb.main() == 0
    assert json.loads(capsys.readouterr().out) == sentinel


def test_main_propagates_analyze_exception(monkeypatch):
    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(scb, "analyze", boom)
    with pytest.raises(RuntimeError, match="boom"):
        scb.main()


def test_main_real_default_output(monkeypatch, capsys):
    monkeypatch.delenv("HOST_RAM_MB", raising=False)
    monkeypatch.delenv("ZRAM_MB", raising=False)
    assert scb.main() == 0
    data = json.loads(capsys.readouterr().out)
    assert data["dry_run"] is True
    assert data["budget"]["per_child_mb"] == 409
    assert data["proposed_patch"]["compaction"]["max_children"] == 24
