"""The local LLM MCP tools (ADR-0056): ask the owner's local model, and see which models
may be asked and whether the laptop is on."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Final

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from enikk_kernel.errors import EnikkError

if TYPE_CHECKING:
    from enikk_localllm.service import LocalLlmService

SERVER_NAME: Final = "enikk-localllm"
ASKS: Final = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
LOOKS: Final = ToolAnnotations(read_only_hint=True, open_world_hint=True)

Prompt = Annotated[str, Field(min_length=1, max_length=100_000)]
System = Annotated[str, Field(max_length=20_000)]
MaxTokens = Annotated[int, Field(ge=1, le=8192)]
Temperature = Annotated[float, Field(ge=0, le=2)]


def build_server(service: LocalLlmService) -> MCPServer:
    server = MCPServer(
        SERVER_NAME,
        instructions=(
            "The owner's local LLM on their laptop over the tailnet (ADR-0056). It costs "
            "nothing and the data stays on the owner's devices, but it is slow (about 10 "
            "output tokens per second, one call at a time) and is often off. Use it for "
            "simple work such as summarizing, translating, classifying or extracting; do not "
            "trust it for facts or judgement."
        ),
    )

    @server.tool(annotations=ASKS)
    async def local_chat(
        prompt: Prompt,
        system: System = "",
        max_tokens: MaxTokens = 1024,
        think: bool = False,
        temperature: Temperature = 0.2,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Ask the owner's local LLM one question and get its answer (no history).
        system: an optional system prompt. max_tokens: output limit; about 10 tokens
        per second, so 1024 takes about 100 s. think: let the model think first; much
        slower (often 1000 extra tokens), so leave it off unless the task needs reasoning.
        model: leave empty for the default (local_models lists them). Fails when the
        owner's laptop is off; then do the work another way."""
        try:
            result = await service.chat(
                prompt=prompt,
                system=system,
                max_tokens=max_tokens,
                temperature=temperature,
                think=think,
                model=model,
            )
        except EnikkError as exc:
            raise ToolError(str(exc)) from exc
        dumped: dict[str, Any] = result.model_dump(mode="json")
        return dumped

    @server.tool(annotations=LOOKS)
    async def local_models() -> dict[str, Any]:
        """Whether the owner's local LLM is on now, and the models local_chat may use."""
        dumped: dict[str, Any] = (await service.models()).model_dump(mode="json")
        return dumped

    return server
