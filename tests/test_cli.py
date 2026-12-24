import io
import sys
from types import SimpleNamespace

from anki.collection import Collection

from anki_native_agent_mcp import cli
from tests.conftest import DEAD_ENDPOINT


def test_login_prints_key(monkeypatch, capsys):
    calls = []

    def login(self, user, password, endpoint):
        calls.append((user, password, endpoint))
        return SimpleNamespace(hkey="the-key")

    monkeypatch.setattr(Collection, "sync_login", login)
    monkeypatch.setattr(sys, "stdin", io.StringIO("u\n"))
    monkeypatch.setattr(cli, "getpass", lambda prompt="": "p")
    assert cli.main(["login", "--print-key", "--endpoint", "https://sync.example/"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "the-key\n"
    assert "AnkiWeb email" in captured.err
    assert calls == [("u", "p", "https://sync.example/")]


def test_login_failure_is_reported(monkeypatch, capsys):
    # Unreachable: NetworkError (a bad password is a SyncError); cli catches both.
    monkeypatch.setattr(sys, "stdin", io.StringIO("u\n"))
    monkeypatch.setattr(cli, "getpass", lambda prompt="": "wrong")
    assert cli.main(["login", "--print-key", "--endpoint", DEAD_ENDPOINT]) == 1
    captured = capsys.readouterr()
    assert "Login failed" in captured.err and captured.out == ""


def test_reject_remote_http_before_prompt():
    import pytest

    with pytest.raises(SystemExit) as exc:
        cli.main(["login", "--print-key", "--endpoint", "http://sync.example"])
    assert exc.value.code == 2


def test_private_state(tmp_path, caplog):
    import os

    state = tmp_path / "new"
    key = tmp_path / "key"
    key.touch(mode=0o600)
    old = os.umask(0)
    try:
        cli._prepare_storage(state, key)
        (state / "data").touch()
        assert state.stat().st_mode & 0o777 == 0o700
        assert (state / "data").stat().st_mode & 0o777 == 0o600
        assert not caplog.records
        state.chmod(0o755)
        key.chmod(0o640)
        cli._prepare_storage(state, key)
        assert len(caplog.records) == 2
        assert state.stat().st_mode & 0o777 == 0o755
        assert key.stat().st_mode & 0o777 == 0o640
    finally:
        os.umask(old)
