"""The credential timestamp must be ISO-8601 that TypeORM can parse."""

import datetime
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))

import n8n_creds_sync as sync  # noqa: E402
from n8n_creds_sync import iso_now  # noqa: E402


def test_iso_now_is_parseable_and_not_double_suffixed():
    ts = iso_now()
    assert ts.endswith("Z")
    assert "+00:00" not in ts, "TypeORM rejects '…+00:00Z' (broke 41 rows once)"
    datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _mirror(tmp_path, record_mode):
    store = tmp_path / "mirror"
    store.mkdir()
    canary = "synthetic-mirror-canary"
    index = store / "index.json"
    record = store / "item.json"
    index.write_text('[{"file":"item.json","name":"Synthetic"}]')
    record.write_text('{"name":"Synthetic API","value":"' + canary + '"}')
    index.chmod(0o600)
    record.chmod(record_mode)
    return store, canary


def test_load_mirror_accepts_owner_only_files(tmp_path, monkeypatch):
    store, canary = _mirror(tmp_path, 0o600)
    monkeypatch.setattr(sync, "STORE", store)
    loaded = sync.load_mirror()
    assert loaded[0]["data"]["value"].endswith(canary)


@pytest.mark.parametrize("mode", [0o640, 0o644])
def test_load_mirror_refuses_group_or_other_readable_files(
        tmp_path, monkeypatch, caplog, capsys, mode):
    store, canary = _mirror(tmp_path, mode)
    monkeypatch.setattr(sync, "STORE", store)
    with pytest.raises(RuntimeError, match="insecure permissions") as exc:
        sync.load_mirror()
    captured = capsys.readouterr()
    assert canary not in str(exc.value)
    assert canary not in caplog.text
    assert canary not in captured.out + captured.err
