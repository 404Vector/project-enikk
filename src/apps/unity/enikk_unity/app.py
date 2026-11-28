"""The HTTP application: the MCP endpoint and a health check."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.routing import Route

from enikk_unity.relay import build_server

if TYPE_CHECKING:
    from starlette.applications import Starlette
    from starlette.requests import Request

    from enikk_core_client.mcp_tokens import TokenVerifier
    from enikk_unity.relay import Relay

MCP_PATH: Final = "/mcp"
HEALTH_PATH: Final = "/healthz"


def create_app(
    relay: Relay, verifier: TokenVerifier, *, allowed_hosts: tuple[str, ...]
) -> Starlette:
    """Stateless towards agentgateway: each request stands alone (ADR-0044 §2)."""
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[pattern for host in allowed_hosts for pattern in (host, f"{host}:*")],
    )
    return build_server(relay, verifier).streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=security,
        custom_starlette_routes=[Route(HEALTH_PATH, _health, methods=["GET"])],
    )


async def _health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})
