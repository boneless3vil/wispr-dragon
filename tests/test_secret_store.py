"""The API key is not readable in the saved client config."""

import json
import sys

import pytest

from wispr_dragon.client import secret_store
from wispr_dragon.client.app import WisprDragonClient

REAL_PROTECT = secret_store.protect  # before conftest's stand-in


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_windows_round_trip():
    stored = REAL_PROTECT("s3cret-ключ")
    assert stored and "s3cret" not in stored
    assert secret_store.unprotect(stored) == "s3cret-ключ"
    assert secret_store.unprotect("bm90IGl0") is None


@pytest.fixture
def reversible(monkeypatch):
    monkeypatch.setattr(secret_store, "protect", lambda s: s[::-1] if s else None)
    monkeypatch.setattr(secret_store, "unprotect", lambda s: None if s == "bad" else s[::-1])


def test_saved_key_is_protected_and_read_back(tmp_path, reversible):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"server_url": "ws://h:1", "api_key": "abc", "extra": 1}))
    client = WisprDragonClient(config_path=path)
    assert client._key_in_clear and client.config["api_key"] == "abc"
    client._save_config()
    assert json.loads(path.read_text()) == {
        "server_url": "ws://h:1", "extra": 1, "api_key_protected": "cba"}
    again = WisprDragonClient(config_path=path)
    assert again.config["api_key"] == "abc" and not again._key_in_clear
    assert "api_key_protected" not in again.config


def test_unreadable_key_asks_for_setup(tmp_path, reversible):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"server_url": "ws://h:1", "api_key_protected": "bad"}))
    assert WisprDragonClient(config_path=path).config["api_key"] == ""


def test_a_key_typed_into_the_file_wins(tmp_path, reversible):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"api_key": "new", "api_key_protected": "dlo"}))
    assert WisprDragonClient(config_path=path).config["api_key"] == "new"
