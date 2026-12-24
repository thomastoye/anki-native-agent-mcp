import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from anki_native_agent_mcp.auth import AccessGuard

TEAM = "team.cloudflareaccess.com"
AUD = "aud123"
HOST = "anki-mcp.example.org"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUB = _KEY.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
)


def _token(**claims) -> str:
    body = {"aud": [AUD], "iss": f"https://{TEAM}", "exp": int(time.time()) + 600}
    body.update(claims)
    body = {k: v for k, v in body.items() if v is not None}
    return jwt.encode(body, _KEY, algorithm="RS256", headers={"kid": "k1"})


@pytest.fixture(autouse=True)
def _fake_jwks(monkeypatch):
    class _K:
        key = _PUB

    monkeypatch.setattr(PyJWKClient, "get_signing_key_from_jwt", lambda self, t: _K())


@pytest.fixture
async def client():
    inner = Starlette(routes=[Route("/mcp", lambda r: PlainTextResponse("ok"), methods=["GET"])])
    app = AccessGuard(inner, team_domain=TEAM, aud=AUD, allowed_hosts=[HOST], allowed_emails=["*"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=f"http://{HOST}"
    ) as c:
        yield c


async def test_valid_token_passes(client):
    r = await client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": _token()})
    assert (r.status_code, r.text) == (200, "ok")


async def test_missing_token_401(client):
    assert (await client.get("/mcp")).status_code == 401


async def test_garbage_token_401(client):
    r = await client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": "not.a.jwt"})
    assert r.status_code == 401


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": ["other-app"]},
        {"iss": "https://evil.cloudflareaccess.com"},
        {"exp": int(time.time()) - 10},
        {"exp": None},
    ],
    ids=["wrong-aud", "wrong-iss", "expired", "no-exp"],
)
async def test_bad_claims_401(client, claims):
    r = await client.get("/mcp", headers={"Cf-Access-Jwt-Assertion": _token(**claims)})
    assert r.status_code == 401


@pytest.mark.parametrize("host", ["evil.example", f"{HOST}:443", "127.0.0.1:8430"])
async def test_wrong_host_421_even_with_valid_token(client, host):
    r = await client.get("/mcp", headers={"Host": host, "Cf-Access-Jwt-Assertion": _token()})
    assert r.status_code == 421


async def test_host_match_is_case_insensitive(client):
    r = await client.get(
        "/mcp", headers={"Host": HOST.upper(), "Cf-Access-Jwt-Assertion": _token()}
    )
    assert r.status_code == 200


async def _app_with(**kw):
    inner = Starlette(
        routes=[Route("/mcp", lambda r: PlainTextResponse("ok"), methods=["GET", "POST"])]
    )
    return AccessGuard(inner, team_domain=TEAM, aud=AUD, allowed_hosts=[HOST], **kw)


async def test_email_allowlist():
    app = await _app_with(allowed_emails=["Me@Example.org"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=f"http://{HOST}"
    ) as c:
        ok = await c.get(
            "/mcp", headers={"Cf-Access-Jwt-Assertion": _token(email="me@example.org")}
        )
        assert ok.status_code == 200
        for tok in (_token(email="other@example.org"), _token()):
            r = await c.get("/mcp", headers={"Cf-Access-Jwt-Assertion": tok})
            assert r.status_code == 401


async def test_oversized_body_is_refused(client):
    from anki_native_agent_mcp.auth import MAX_BODY_BYTES

    r = await client.post(
        "/mcp",
        headers={"Cf-Access-Jwt-Assertion": _token()},
        content=b"x" * (MAX_BODY_BYTES + 1),
    )
    assert r.status_code == 413


async def test_websocket_is_closed_without_reaching_the_app():
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope["type"])

    app = AccessGuard(inner, team_domain=TEAM, aud=AUD, allowed_hosts=[HOST], allowed_emails=["*"])
    sent = []

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "websocket.connect"}

    await app({"type": "websocket", "headers": [(b"host", HOST.encode())]}, receive, send)
    assert reached == [] and sent == [{"type": "websocket.close", "code": 1008}]


@pytest.mark.parametrize(
    "origin",
    [
        "null",
        "",
        f"http://{HOST}",
        f"https://{HOST}.example",
        "https://other.example",
        f"https://{HOST}:8080",
    ],
)
async def test_untrusted_origin(client, origin):
    response = await client.get(
        "/mcp", headers={"Origin": origin, "Cf-Access-Jwt-Assertion": _token()}
    )
    assert response.status_code == 403


async def test_matching_origin(client):
    response = await client.get(
        "/mcp", headers={"Origin": f"https://{HOST}", "Cf-Access-Jwt-Assertion": _token()}
    )
    assert response.status_code == 200


async def test_duplicate_origin(client):
    response = await client.get(
        "/mcp",
        headers=[
            ("Origin", "null"),
            ("Origin", f"https://{HOST}"),
            ("Cf-Access-Jwt-Assertion", _token()),
        ],
    )
    assert response.status_code == 403
