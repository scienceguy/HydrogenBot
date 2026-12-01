"""The wheel must contain the local import graph for both console scripts."""
import tomllib
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
ENTRYPOINT_MODULES = {
    "agent_bus", "agent_identity", "binance_feed", "box_arbitrage",
    "brti_tracker", "config", "control", "crossvenue", "crossvenue_edge",
    "crossvenue_history", "emit", "events", "expiry_core", "fees", "gates",
    "gbm", "kalshi_client", "kalshi_ws", "kl_tools", "ladder_strategy",
    "latency", "llm_eval", "local", "local_db", "market_finder",
    "mempalace_bridge", "ml_model", "model", "n8n_client",
    "n8n_webhook_auth", "paper_mode", "pnl_reconcile", "poly_us_stream",
    "poly_us_trader", "polymarket_us_client", "rate_limit", "report_state",
    "resilience", "resting_guard", "risk", "signals", "sizing", "tick_bus",
    "trader",
}


def test_py_modules_cover_both_entrypoint_import_graphs():
    project = tomllib.loads((REPO / "pyproject.toml").read_text())
    modules = set(project["tool"]["setuptools"]["py-modules"])

    assert ENTRYPOINT_MODULES <= modules, sorted(ENTRYPOINT_MODULES - modules)
    assert "cfb_monitor" not in modules
    packages = project["tool"]["setuptools"]["packages"]["find"]["include"]
    assert "cfb_monitor" not in packages


def test_license_expression_has_no_legacy_classifier():
    project = tomllib.loads((REPO / "pyproject.toml").read_text())

    assert project["project"]["license"] == "Apache-2.0"
    assert not any(item.startswith("License ::")
                   for item in project["project"]["classifiers"])


def test_dependencies_use_pep_621_array():
    project = tomllib.loads((REPO / "pyproject.toml").read_text())

    dependencies = project["project"]["dependencies"]
    assert isinstance(dependencies, list)
    assert "polymarket-us>=2.4.1" in dependencies


def test_console_scripts_use_setuptools_table_syntax():
    project = tomllib.loads((REPO / "pyproject.toml").read_text())

    assert project["project"]["entry-points"]["console_scripts"] == {
        "hydrogenbot": "trader:main",
        "hydrogenbot-poly": "poly_us_trader:main",
    }
