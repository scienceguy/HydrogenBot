"""Guard the fdaa7df bug class: an autouse fixture name in a closer conftest
shadows an identically-named autouse fixture in a farther one, and the outer
one then NEVER RUNS - silently. That is exactly how tests/conftest.py's
``_isolate_config`` disabled the root conftest's session-wide restore and
leaked DRY_RUN/state/caches into 16 test_trader failures for months.

Static, deterministic, and cheap: collect the autouse fixture names defined in
the root conftest and in tests/conftest and assert the sets are disjoint. Add
new autouse fixtures freely - just never reuse an outer name.
"""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONFTESTS = [REPO / "conftest.py", REPO / "tests" / "conftest.py"]


def _autouse_fixture_names(path):
    names = set()
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for dec in node.decorator_list:
            call = dec.func if isinstance(dec, ast.Call) else dec
            dotted = []
            cur = call
            while isinstance(cur, ast.Attribute):
                dotted.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                dotted.append(cur.id)
            dotted.reverse()
            if dotted[-2:] != ["pytest", "fixture"]:
                continue
            # autouse can be positional or by keyword
            autouse = False
            if isinstance(dec, ast.Call):
                for kw in dec.keywords:
                    if kw.arg == "autouse" and getattr(kw.value, "value", False) is True:
                        autouse = True
                for arg in dec.args:
                    if isinstance(arg, ast.Constant) and arg.value is True:
                        autouse = True
            if autouse:
                names.add(node.name)
    return names


def test_no_autouse_fixture_name_collision_between_conftests():
    seen = {}
    for path in CONFTESTS:
        assert path.is_file(), f"missing conftest: {path}"
        for name in _autouse_fixture_names(path):
            assert name not in seen, (
                f"autouse fixture '{name}' is defined in both {seen[name]} and "
                f"{path}: the closer conftest shadows the outer one and the outer "
                "restore never runs (the fdaa7df bug class). Rename one of them."
            )
            seen[name] = path
