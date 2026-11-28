"""The file MCP tools (ADR-0055): put a thread's file into the owner's SFTPGo store, get
one into the thread's tmp, list a folder, move a file, delete a file in the deletable
folders. File
bytes never pass through the tool results; only paths, sizes and times do."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Annotated, Any, Final

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from enikk_core_client.mcp_tokens import TokenRejectedError
from enikk_kernel.errors import EnikkError

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from enikk_core_client.mcp_tokens import TaskClaims, TokenVerifier
    from enikk_files.service import FileService
    from enikk_kernel.models import FrozenModel

_log = logging.getLogger(__name__)

SERVER_NAME: Final = "enikk-files"
SERVER: Final = "files"
"""The server name in task tokens (``files:<tool>``)."""
WRITES: Final = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
DELETES: Final = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
)
READS: Final = ToolAnnotations(read_only_hint=True, open_world_hint=True)
StorePath = Annotated[str, Field(max_length=2048)]


def build_server(service: FileService, verifier: TokenVerifier) -> MCPServer:
    server = MCPServer(
        SERVER_NAME,
        instructions=(
            "The owner's file store (SFTPGo on the owner's tailnet, ADR-0055). Paths are "
            "in the store, e.g. exchange/to-unity/hero.png; you reach only the folders you "
            "are given. The owner's Windows PC sees the same store, so "
            "the Unity tools can read and write it there. File bytes never pass through "
            "tool results."
        ),
    )

    @server.tool(annotations=WRITES)
    async def file_put(
        path: str, ctx: Context, dest: StorePath = "", overwrite: bool = False
    ) -> dict[str, Any]:
        """Upload one of this thread's files (under its tmp or worktree) to the store.
        dest: the store path; empty puts the file at the top, a path ending in / is a
        folder that keeps the file name. Missing folders are created. An existing file
        is replaced only with overwrite=true."""
        claims, session = await _caller(verifier, ctx, "file_put")
        return await _call(service.put(claims.agent, session, path, dest, overwrite=overwrite))

    @server.tool(annotations=WRITES)
    async def file_get(path: StorePath, ctx: Context) -> dict[str, Any]:
        """Download a file from the store into this thread's tmp, under files/ with the
        same folders. Returns the local path, ready for send_file or other tools."""
        claims, session = await _caller(verifier, ctx, "file_get")
        return await _call(service.get(claims.agent, session, path))

    @server.tool(annotations=READS)
    async def file_list(ctx: Context, folder: StorePath = "") -> dict[str, Any]:
        """List one folder of the store (empty: the top): names, kinds,
        sizes and modified times."""
        claims, _ = await _caller(verifier, ctx, "file_list")
        return await _call(service.list_folder(claims.agent, folder))

    @server.tool(annotations=WRITES)
    async def file_move(source: StorePath, dest: StorePath, ctx: Context) -> dict[str, Any]:
        """Move or rename one file inside the store. dest: the new store path; a path
        ending in / is a folder that keeps the file name. Missing folders are created.
        It never replaces a file that is already at dest, and never moves folders."""
        claims, _ = await _caller(verifier, ctx, "file_move")
        return await _call(service.move(claims.agent, source, dest))

    @server.tool(annotations=DELETES)
    async def file_delete(path: StorePath, ctx: Context) -> dict[str, Any]:
        """Delete one file from the store. It cannot be undone. Only files inside the
        folders where deleting is allowed (exchange by default); folders are never
        deleted."""
        claims, _ = await _caller(verifier, ctx, "file_delete")
        return await _call(service.delete(claims.agent, path))

    return server


async def _caller(verifier: TokenVerifier, ctx: Context, tool: str) -> tuple[TaskClaims, uuid.UUID]:
    """The calling agent and session, from core's task token once it is checked and
    names the tool (ADR-0055 §3)."""
    try:
        claims = await verifier.verify(ctx.headers)
        if not claims.allows(SERVER, tool):
            raise TokenRejectedError(f"the task's token does not allow {tool}")
        return claims, uuid.UUID(claims.session)
    except TokenRejectedError as exc:
        _log.warning("refused %s: %s", tool, exc)
        raise ToolError(str(exc)) from exc
    except ValueError as exc:
        raise ToolError("the task token's session is not a UUID") from exc


async def _call(pending: Awaitable[FrozenModel]) -> dict[str, Any]:
    try:
        result = await pending
    except EnikkError as exc:
        raise ToolError(str(exc)) from exc
    dumped: dict[str, Any] = result.model_dump(mode="json")
    return dumped
