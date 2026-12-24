import time

import httpx
import jwt
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKClient

from anki_native_agent_mcp.app import build_app
from anki_native_agent_mcp.config import Settings
from tests.test_tools import StubService

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUB = KEY.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
)
HOST = "anki-mcp.example.org"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _settings(tmp_path):
    return Settings(
        state_dir=tmp_path,
        sync_key_file=tmp_path / "k",
        cf_access_team_domain="team.cloudflareaccess.com",
        cf_access_aud="aud",
        allowed_emails=["*"],
        allowed_hosts=[HOST],
    )


def _token():
    return jwt.encode(
        {"aud": ["aud"], "iss": "https://team.cloudflareaccess.com", "exp": int(time.time()) + 60},
        KEY,
        algorithm="RS256",
    )


async def test_initialize_through_guard(tmp_path, monkeypatch):
    class _K:
        key = PUB

    monkeypatch.setattr(PyJWKClient, "get_signing_key_from_jwt", lambda self, t: _K())
    app = build_app(_settings(tmp_path), StubService())
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    async with (
        LifespanManager(app) as m,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=m.app), base_url=f"https://{HOST}"
        ) as c,
    ):
        denied = await c.post("/mcp", json=init, headers=MCP_HEADERS)
        assert denied.status_code == 401
        ok = await c.post(
            "/mcp", json=init, headers={**MCP_HEADERS, "Cf-Access-Jwt-Assertion": _token()}
        )
        assert ok.status_code == 200, ok.text
        assert "anki-native-agent-mcp" in ok.text
