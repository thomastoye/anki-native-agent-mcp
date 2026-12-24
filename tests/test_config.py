from pathlib import Path

import pytest
from pydantic import ValidationError

from anki_native_agent_mcp.config import Settings, read_sync_key


def _env(monkeypatch, tmp_path: Path, **overrides: str) -> None:
    base = {
        "ANKI_MCP_STATE_DIR": str(tmp_path),
        "ANKI_MCP_SYNC_KEY_FILE": str(tmp_path / "key"),
        "ANKI_MCP_CF_ACCESS_TEAM_DOMAIN": "team.cloudflareaccess.com",
        "ANKI_MCP_CF_ACCESS_AUD": "aud123",
        "ANKI_MCP_ALLOWED_EMAILS": "*",
        "ANKI_MCP_ALLOWED_HOSTS": "anki-mcp.example.org",
    }
    base.update(overrides)
    for k, v in base.items():
        monkeypatch.setenv(k, v)


def test_defaults(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    s = Settings()
    assert (s.host, s.port) == ("127.0.0.1", 8430)
    assert s.auto_sync_after_seconds == 300
    assert s.sync_endpoint is None
    assert s.collection_path == tmp_path / "collection.anki2"


def test_allowed_hosts_comma_separated_and_lowercased(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, ANKI_MCP_ALLOWED_HOSTS="Anki-MCP.example.org, other.example")
    assert Settings().allowed_hosts == ["anki-mcp.example.org", "other.example"]


@pytest.mark.parametrize("missing", ["ANKI_MCP_CF_ACCESS_TEAM_DOMAIN", "ANKI_MCP_CF_ACCESS_AUD"])
def test_refuses_half_configured_access(monkeypatch, tmp_path, missing):
    _env(monkeypatch, tmp_path)
    monkeypatch.setenv(missing, "")
    with pytest.raises(ValidationError, match="Cloudflare Access"):
        Settings()


def test_requires_allowed_hosts(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, ANKI_MCP_ALLOWED_HOSTS="")
    with pytest.raises(ValidationError, match="ALLOWED_HOSTS"):
        Settings()


def test_read_sync_key_strips(tmp_path):
    p = tmp_path / "key"
    p.write_text("  abc123\n")
    assert read_sync_key(p) == "abc123"


def test_read_sync_key_rejects_empty(tmp_path):
    p = tmp_path / "key"
    p.write_text("\n")
    with pytest.raises(RuntimeError, match="empty"):
        read_sync_key(p)


def test_read_sync_key_missing_file(tmp_path):
    with pytest.raises(RuntimeError, match="not found"):
        read_sync_key(tmp_path / "nope")


@pytest.mark.parametrize("value", ["", " , ", "*,me@example.org", "user", "*@example.org"])
def test_explicit_access(monkeypatch, tmp_path, value):
    _env(monkeypatch, tmp_path, ANKI_MCP_ALLOWED_EMAILS=value)
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    "url",
    [
        "http://sync.example",
        "http://localhost.example",
        "ftp://localhost",
        "https://",
        "http://localhost\\@example.org",
    ],
)
def test_invalid_endpoint(monkeypatch, tmp_path, url):
    _env(monkeypatch, tmp_path, ANKI_MCP_SYNC_ENDPOINT=url)
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    "url",
    ["https://sync.example/path", "http://localhost:1234", "http://127.0.0.1", "http://[::1]:8080"],
)
def test_valid_endpoint(monkeypatch, tmp_path, url):
    _env(
        monkeypatch,
        tmp_path,
        ANKI_MCP_SYNC_ENDPOINT=url,
        ANKI_MCP_ALLOWED_EMAILS="Me@example.org, Other@example.org",
    )
    assert Settings().allowed_emails == ["me@example.org", "other@example.org"]
