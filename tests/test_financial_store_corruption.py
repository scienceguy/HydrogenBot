"""Existing but unreadable financial stores must fail closed."""
import json

import pytest

import config
import trader


def test_corrupt_paper_positions_refuses_startup_without_reseeding(
        tmp_path, monkeypatch):
    positions_file = tmp_path / "paper_positions.json"
    positions_file.write_text("{invalid json")
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(trader, "PAPER_POSITIONS_FILE", positions_file)

    with pytest.raises(json.JSONDecodeError):
        trader._load_paper_positions()

    assert positions_file.read_text() == "{invalid json"
