"""Every symbol the growth sim READS must exist on the module it reads it from.

MEASURED 2026-12-07 (def9be1): `scripts/dryrun_growth_sim.py` read
`signals._reference_divergence_block`, a LIVE-only symbol that was never
landed. The resulting AttributeError was swallowed by the bare
`except Exception: continue` around `sig.evaluate` in `simulate()`, so all six
replay assertions saw `attempts == 0` and the tool that produces the goal's
headline number reported "never (no growth)" for five days of real tape.

A missing symbol is not a crash here - it is a silent blank. This file is the
named check: it parses the sim's source, resolves every `module.attr` read
against the module it names, and fails when the attribute is absent. Reads
inside `hasattr`/`getattr`/`setattr` are absence-tolerant by construction and
are exempt; every other unguarded read must resolve.
"""

import ast
import importlib
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SIM = REPO / "scripts" / "dryrun_growth_sim.py"

# Absence-tolerant builtins: a read wrapped in one of these is a guarded read.
_GUARDED_CALLS = {"hasattr", "getattr", "setattr", "delattr"}

# Repo modules the sim was written against (stdlib reads are noise here).
_GUARDED_MODULES = {"config", "fees", "gates", "signals", "market_finder"}


def _module_aliases(tree: ast.Module) -> dict:
    """`import x as y` / `import x` bindings in the sim, mapped to module name."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                aliases[a.asname or a.name.split(".")[0]] = a.name
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.level == 0:
                # `from risk import RiskManager` binds a NAME, not an alias;
                # only `from x import y as z` of a module is a module alias.
                for a in node.names:
                    if a.asname:
                        aliases[a.asname] = f"{node.module}.{a.name}"
    return aliases


def _unguarded_attribute_reads(tree: ast.Module, aliases: dict) -> list:
    """(line, alias, attr) for every absence-INtolerant module.attr read."""
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    # Attribute nodes that appear anywhere inside a guarded call's arguments.
    guarded = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id not in _GUARDED_CALLS:
            continue
        for arg in node.args:
            for sub in ast.walk(arg):
                if isinstance(sub, ast.Attribute):
                    guarded.add(id(sub))

    # The guarded-patch idiom: `if hasattr(mod, "x"): mod.x = ...` reads mod.x
    # inside the if-body, and that read is guarded by the hasattr beside it.
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        named = set()
        for sub in ast.walk(node.test):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                    and sub.func.id in _GUARDED_CALLS):
                for arg in sub.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        named.add(arg.value)
        if not named:
            continue
        for stmt in node.body:
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Attribute) and sub.attr in named:
                    guarded.add(id(sub))

    reads = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if not isinstance(node.ctx, ast.Load):
            continue                      # a write installs the symbol
        if id(node) in guarded:
            continue                      # hasattr/getattr tolerate absence
        if not isinstance(node.value, ast.Name):
            continue                      # only direct module aliases
        alias = node.value.id
        if alias not in aliases:
            continue
        reads.append((node.lineno, alias, node.attr))
    return sorted(set(reads))


def test_growth_sim_only_reads_symbols_that_exist():
    tree = ast.parse(SIM.read_text(), filename=str(SIM))
    aliases = _module_aliases(tree)
    reads = _unguarded_attribute_reads(tree, aliases)
    assert reads, (
        "the check found no module.attr reads in the sim - it is not looking")

    loaded = {}

    def _mod(alias):
        if alias not in loaded:
            name = aliases[alias]
            try:
                loaded[alias] = importlib.import_module(name)
            except ImportError:            # not a module alias at all
                loaded[alias] = None
        return loaded[alias]

    missing = []
    for line, alias, attr in reads:
        mod = _mod(alias)
        if mod is None:
            continue
        if attr not in dir(mod):
            missing.append(f"scripts/dryrun_growth_sim.py:{line} reads "
                           f"{aliases[alias]}.{attr} - absent from that module"
                           f" (simulate() would swallow the AttributeError)")
    assert not missing, "the growth sim reads symbols that do not exist:\n" + \
        "\n".join(missing)


def test_replay_reaches_the_gate_at_least_once():
    """The replay must actually CALL the gate, not blank inside its wrapper.

    The defect this pair of tests was written for was invisible precisely
    because `_recorded_feed.__enter__` ran and raised INSIDE it, so every entry
    event died before `sig.evaluate` and `attempts` stayed 0. Counting calls to
    the gate catches that class of silent blank however the wrapper fails.
    """
    sys.path.insert(0, str(REPO))
    import config
    import risk as risk_mod
    import signals
    real_evaluate = signals.evaluate
    calls = {"n": 0}

    def counting_evaluate(*a, **kw):
        calls["n"] += 1
        return []

    # The sim's own module-level import of signals is the same module object.
    # exec_module also runs the sim's import-time patches (config.DRY_RUN=True,
    # signals._compute_kl_divergence stub, risk.time replaced by the sim's
    # fake clock). Restoring them after simulate() matters: measured
    # 2026-12-16, the leaked fake risk.time (stuck at the replay's last
    # simulated minute, 1_700_000_xxx) broke test_n3_events' day-rollover
    # test much later in the session. test_dryrun_growth_sim._load_module
    # restores the same three patches for the same reason.
    saved = (config.DRY_RUN, risk_mod.time, signals._compute_kl_divergence)
    spec = importlib.util.spec_from_file_location(
        "dryrun_growth_sim_reach", str(SIM))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    signals.evaluate = counting_evaluate
    try:
        # Entry minutes 8..14 all carry a quote, so the events reach the gate.
        book = {m: {"bid": 88, "ask": 90, "spot": 100.0,
                    "sigma_per_min": 0.002, "volume": 100,
                    "yes_vol": 100, "no_vol": 100}
                for m in range(8, 15)}
        meta = {
            "open_ts": 1_700_000_000, "close_ts": 1_700_000_000 + 900,
            "strike": 100.0, "series": "KXBTC15M", "yes_won": True,
            "expiration": 100.0, "book": book, "has_result": True,
        }
        s = module.simulate({"KXBTC15M-TEST": meta}, days_n=1, start_balance=35.0)
    finally:
        signals.evaluate = real_evaluate
        config.DRY_RUN, risk_mod.time, signals._compute_kl_divergence = saved
    assert calls["n"] >= 1, (
        "simulate() never called sig.evaluate - the replay measured nothing "
        "(the gate is unreachable or the wrapper swallowed an error)")