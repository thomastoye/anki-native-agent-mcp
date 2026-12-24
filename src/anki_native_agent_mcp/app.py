from contextlib import asynccontextmanager

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Mount

from .auth import MAX_BODY_BYTES, AccessGuard
from .config import Settings
from .tools import build_mcp


def build_app(settings: Settings, service):
    mcp = build_mcp(service, disabled=settings.disabled_tools)
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        # One cap for the request body, AccessGuard's (media uploads are up to
        # 5 MB, base64 in JSON; the SDK's default is 4 MiB).
        max_request_body_size=MAX_BODY_BYTES,
        # Host is enforced by AccessGuard (bare public host only); the SDK's
        # loopback-only default would 421 every tunnelled request.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @asynccontextmanager
    async def lifespan(app):
        async with inner.router.lifespan_context(app):
            yield

    outer = Starlette(routes=[Mount("/", app=inner)], lifespan=lifespan)
    return AccessGuard(
        outer,
        team_domain=settings.cf_access_team_domain,
        aud=settings.cf_access_aud,
        allowed_hosts=settings.allowed_hosts,
        allowed_emails=settings.allowed_emails,
    )
