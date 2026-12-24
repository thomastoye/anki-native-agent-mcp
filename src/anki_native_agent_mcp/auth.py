"""Origin-side gate: only Cloudflare-Access-authenticated requests for our host.

Cloudflare Access does OAuth at the edge and stamps every forwarded request with
a JWT. Verifying it here means even a local process on the box cannot call the
MCP without a token Access signed for this application (aud) and team (iss).
"""

import json
import logging

import anyio
import anyio.to_thread
import jwt
from jwt import PyJWKClient

log = logging.getLogger(__name__)

# Media uploads are at most 5 MB per call, sent as base64 inside JSON.
MAX_BODY_BYTES = 16 * 1024 * 1024


class AccessGuard:
    def __init__(
        self,
        app,
        *,
        team_domain: str,
        aud: str,
        allowed_hosts: list[str],
        allowed_emails: list[str],
    ):
        self._app = app
        self._issuer = f"https://{team_domain}"
        self._aud = aud
        self._hosts = {h.lower() for h in allowed_hosts}
        self._emails = {e.strip().lower() for e in allowed_emails if e.strip()}
        # Caches keys by kid; an unknown kid refetches at most every 30 s
        # (PyJWT's cooldown), so a stream of forged kids cannot hammer Cloudflare.
        self._jwks = PyJWKClient(
            f"https://{team_domain}/cdn-cgi/access/certs", cache_keys=True, timeout=10
        )
        # Own threads: tools waiting on the collection lock fill anyio's shared
        # pool, and must not hold up checking who is calling.
        self._limiter = anyio.CapacityLimiter(4)

    def _verify(self, token: str) -> None:
        key = self._jwks.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience=self._aud,
            issuer=self._issuer,
            options={"require": ["exp"]},
        )
        if self._emails != {"*"} and str(claims.get("email", "")).lower() not in self._emails:
            raise PermissionError("identity not allowed")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self._app(scope, receive, send)
        if scope["type"] != "http":
            # Websockets and anything a future server version adds: nothing
            # here serves them, and none of it gets past without a token.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return None
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if headers.get("host", "").lower() not in self._hosts:
            return await _json(send, 421, {"error": "misdirected request"})
        # Native clients may omit Origin. Browsers must be same-origin over HTTPS.
        origins = [
            v.decode("latin-1").lower() for k, v in scope["headers"] if k.lower() == b"origin"
        ]
        if origins and origins != ["https://" + headers["host"].lower()]:
            return await _json(send, 403, {"error": "untrusted origin"})
        token = headers.get("cf-access-jwt-assertion", "")
        if not token:
            return await _json(send, 401, {"error": "unauthorized"})
        try:
            await anyio.to_thread.run_sync(self._verify, token, limiter=self._limiter)
        except Exception:
            return await _json(send, 401, {"error": "unauthorized"})
        try:
            declared = int(headers.get("content-length", "0"))
        except ValueError:
            return await _json(send, 400, {"error": "bad content-length"})
        if declared > MAX_BODY_BYTES:
            return await _json(send, 413, {"error": "request too large"})
        return await self._app(scope, _capped(receive), send)


def _capped(receive):
    """A body without a length (chunked) is cut off past MAX_BODY_BYTES: the
    app sees the client disconnect."""
    seen = 0

    async def wrapped():
        nonlocal seen
        msg = await receive()
        if msg["type"] == "http.request":
            seen += len(msg.get("body", b""))
            if seen > MAX_BODY_BYTES:
                return {"type": "http.disconnect"}
        return msg

    return wrapped


async def _json(send, status: int, body: dict) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})
