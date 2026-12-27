"""The wheel must contain the local import graph for both console scripts.

The py-modules list must cover every top-level local module reachable from the
entrypoint import graphs (trader.py + poly_us_trader.py), discovered by AST
traversal rather than a hand-written subset. MemPalace is NOT on PyPI and is
installed from local source, so it must not appear in project.dependencies.
"""
import ast
import tomllib
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
PYPROJECT = REPO / "pyproject.toml"
ENTRYPOINT_MODULES = ("trader", "poly_us_trader")


def _project():
    return tomllib.loads(PYPROJECT.read_text())


def _local_module_names():
    """Top-level local .py modules (tracked runtime modules, no scripts/check_/conftest)."""
    return {p.stem for p in REPO.glob("*.py")
            if p.is_file() and not p.stem.startswith(("check_", "conftest"))}


def _discover_local_imports(start_module):
    """Recursively discover top-level local modules imported from start_module."""
    local = _local_module_names()
    seen = set()
    stack = [start_module]
    while stack:
        mod = stack.pop()
        if mod in seen or mod not in local:
            continue
        seen.add(mod)
        path = REPO / f"{mod}.py"
        if not path.exists():
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    stack.append(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    stack.append(node.module.split(".")[0])
    return seen


def _discovered_entrypoint_modules():
    found = set()
    for entry in ENTRYPOINT_MODULES:
        found |= _discover_local_imports(entry)
    return found


def test_py_modules_cover_entrypoint_import_graphs():
    project = _project()
    modules = set(project["tool"]["setuptools"]["py-modules"])
    discovered = _discovered_entrypoint_modules()
    # Every top-level local module reachable from the entrypoints must be
    # packaged so both console scripts import cleanly from the wheel.
    assert discovered <= modules, sorted(discovered - modules)
    assert "cfb_monitor" not in modules
    packages = project["tool"]["setuptools"]["packages"]["find"]["include"]
    assert "cfb_monitor" not in packages


def test_mempalace_not_a_pypi_dependency():
    project = _project()
    dependencies = project["project"]["dependencies"]
    assert isinstance(dependencies, list)
    assert not any(dep.startswith("mempalace") for dep in dependencies), dependencies


def test_dependencies_use_pep_621_array():
    project = _project()
    dependencies = project["project"]["dependencies"]
    assert isinstance(dependencies, list)
    assert "polymarket-us>=2.4.1" in dependencies


def test_console_scripts_use_setuptools_table_syntax():
    project = _project()
    assert project["project"]["entry-points"]["console_scripts"] == {
        "hydrogenbot": "trader:main",
        "hydrogenbot-poly": "poly_us_trader:main",
    }


def test_license_expression_has_no_legacy_classifier():
    project = _project()
    assert project["project"]["license"] == "Apache-2.0"
    assert not any(item.startswith("License ::")
                   for item in project["project"]["classifiers"])
