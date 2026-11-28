"""ModelEngine on the OpenAI Agents SDK, for an OpenAI-compatible endpoint such as the
owner's local model (ADR-0057 §2).

One task is one ``Runner.run``: the prompt is the instructions, the task input the user
message. MCP tools come through agentgateway with core's token for the task (I-05).
Platform tools (memory, send_file, react, ask_agent) call core through the runtime's
ports (ADR-0057 §2). The conversation of a session is kept in a SQLite file per session
on the shared volume (I-11). The model is called directly; the API needs no key.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import openai
import pydantic_core
from agents import (
    Agent,
    FunctionTool,
    ModelSettings,
    OpenAIChatCompletionsModel,
    Runner,
    SQLiteSession,
    set_tracing_disabled,
)
from agents.exceptions import AgentsException, MaxTurnsExceeded
from agents.mcp import MCPServerStreamableHttp, create_static_tool_filter
from pydantic import Field

from enikk_contracts.common import Engine
from enikk_kernel.models import FrozenModel
from enikk_runtime import platform
from enikk_runtime.errors import EngineError
from enikk_runtime.model import EngineResult, TokenUsage

if TYPE_CHECKING:
    from agents import RunContextWrapper

    from enikk_runtime.model import EngineJob
    from enikk_runtime.ports import MemoryKeeper, ThreadPoster

PATH_PREFIX: Final = "/mcp/"
OFF_STATUSES: Final = frozenset({502, 503, 504})
UNUSED_KEY: Final = "unused"
"""The local API takes no key, but the client needs one."""
OFF_REASON: Final = (
    "the local model cannot be reached (the owner's laptop may be off or busy); "
    "try again when it is on"
)

_log = logging.getLogger(__name__)


class OpenAiEngineConfig(FrozenModel):
    base_url: str
    """The OpenAI-compatible API, e.g. ``https://<laptop>.ts.net/v1``."""
    models: tuple[str, ...]
    """Models a prompt may name (I-16)."""
    sessions_dir: Path
    """Where each session's conversation file is kept (the shared volume)."""
    tmp_root: Path | None = None
    """The shared volume's tmp: a session without a workspace may send files from
    ``<tmp_root>/<session>`` (where the file server puts what it gets)."""
    mcp_gateway: str | None = None
    think: bool = False
    """Let the model think before answering; much slower on the local model."""
    temperature: float = Field(default=0.2, ge=0, le=2)
    request_seconds: float = Field(default=300.0, gt=0)
    """One model call."""
    mcp_seconds: float = Field(default=330.0, gt=0)
    """One MCP tool call, unless ``mcp_seconds_by_server`` names the server."""
    mcp_seconds_by_server: dict[str, float] = Field(default_factory=dict)


class OpenAiEngine:
    def __init__(
        self,
        config: OpenAiEngineConfig,
        client: openai.AsyncOpenAI | None = None,
        *,
        memory: MemoryKeeper | None = None,
        thread: ThreadPoster | None = None,
    ) -> None:
        self._config = config
        self._memory = memory
        self._thread = thread
        self._client = client or openai.AsyncOpenAI(
            base_url=config.base_url,
            api_key=UNUSED_KEY,
            timeout=config.request_seconds,
            max_retries=0,
        )
        set_tracing_disabled(True)

    @property
    def engine(self) -> Engine:
        return Engine.OPENAI

    def accepts_model(self, model: str) -> bool:
        return model in self._config.models

    async def run(self, job: EngineJob) -> EngineResult:
        limits = job.definition.limits
        session = SQLiteSession(str(job.session_id), str(self._session_file(job)))
        try:
            async with AsyncExitStack() as stack:
                servers = [await stack.enter_async_context(s) for s in self.mcp_servers(job)]
                agent = Agent(
                    name=job.definition.name,
                    instructions=job.prompt.text,
                    model=OpenAIChatCompletionsModel(
                        model=job.prompt.model, openai_client=self._client
                    ),
                    model_settings=self.model_settings(),
                    mcp_servers=list(servers),
                    tools=list(self.platform_tools(job)),
                )
                async with asyncio.timeout(limits.timeout_seconds):
                    result = await Runner.run(
                        agent, job.input, session=session, max_turns=limits.max_turns
                    )
        except TimeoutError as exc:
            raise EngineError(
                f"the task did not finish within {limits.timeout_seconds} s", retryable=False
            ) from exc
        except MaxTurnsExceeded as exc:
            raise EngineError(
                f"the task did not finish within {limits.max_turns} turns", retryable=False
            ) from exc
        except openai.APIConnectionError as exc:
            raise EngineError(OFF_REASON, retryable=False) from exc
        except openai.APIStatusError as exc:
            if exc.status_code in OFF_STATUSES:
                raise EngineError(OFF_REASON, retryable=False) from exc
            raise EngineError(
                f"the local model refused the request (HTTP {exc.status_code})", retryable=False
            ) from exc
        except AgentsException as exc:
            raise EngineError(
                f"the agent run failed: {type(exc).__name__}", retryable=False
            ) from exc
        finally:
            session.close()
        text = str(result.final_output or "").strip()
        if not text:
            raise EngineError("the local model gave an empty answer", retryable=False)
        usage = result.context_wrapper.usage
        return EngineResult(
            text=text,
            engine_session_id=str(job.session_id),
            model=job.prompt.model,
            usage=TokenUsage(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens),
        )

    def model_settings(self) -> ModelSettings:
        return ModelSettings(
            temperature=self._config.temperature,
            extra_body={"chat_template_kwargs": {"enable_thinking": self._config.think}},
        )

    def platform_tools(self, job: EngineJob) -> list[FunctionTool]:
        """Memory and thread tools unless the definition turns platform defaults off;
        ask_agent with them when it names agents to ask."""
        if not job.definition.tools.platform_defaults:
            return []
        tools: list[platform.PlatformTool] = []
        if self._memory is not None:
            tools += platform.memory_tools(job, self._memory)
        if self._thread is not None:
            tools += platform.thread_tools(job, self._thread, roots=self._roots(job))
        return [_function_tool(tool) for tool in tools]

    def _roots(self, job: EngineJob) -> list[Path]:
        roots = platform.workspace_roots(job)
        if not roots and self._config.tmp_root is not None:
            roots = [self._config.tmp_root / str(job.session_id)]
        return roots

    def mcp_servers(self, job: EngineJob) -> list[MCPServerStreamableHttp]:
        """One server per granted MCP server, at ``<gateway>/mcp/<server>``, with only the
        granted tools. Nothing when the gateway is off or core gave no token."""
        grants = job.definition.tools.mcp
        gateway = self._config.mcp_gateway
        if gateway is None or not grants:
            return []
        if job.mcp_token is None:
            _log.warning("task %s: no MCP token from core; running without MCP tools", job.task_id)
            return []
        base = gateway.rstrip("/")
        headers = {"Authorization": f"Bearer {job.mcp_token.get_secret_value()}"}
        servers = []
        for grant in grants:
            seconds = self._config.mcp_seconds_by_server.get(grant.server, self._config.mcp_seconds)
            params: Any = {
                "url": f"{base}{PATH_PREFIX}{grant.server}",
                "headers": headers,
                "timeout": seconds,
                "sse_read_timeout": seconds,
            }
            servers.append(
                MCPServerStreamableHttp(
                    params,
                    name=grant.server,
                    cache_tools_list=True,
                    client_session_timeout_seconds=seconds,
                    tool_filter=create_static_tool_filter(allowed_tool_names=list(grant.allow)),
                )
            )
        return servers

    def _session_file(self, job: EngineJob) -> Path:
        self._config.sessions_dir.mkdir(parents=True, exist_ok=True)
        return self._config.sessions_dir / f"{job.session_id}.db"

    async def aclose(self) -> None:
        await self._client.close()


def _function_tool(tool: platform.PlatformTool) -> FunctionTool:
    """The SDK's tool for one platform tool. Errors go back to the model as text."""

    async def invoke(_: RunContextWrapper[Any], raw: str) -> str:
        try:
            args = pydantic_core.from_json(raw or "{}")
        except ValueError:
            return "Error: the arguments must be a JSON object."
        if not isinstance(args, dict):
            return "Error: the arguments must be a JSON object."
        reply = await tool.call(args)
        return f"Error: {reply.text}" if reply.is_error else reply.text

    return FunctionTool(
        name=tool.name,
        description=tool.description,
        params_json_schema=tool.schema,
        on_invoke_tool=invoke,
        strict_json_schema=False,
    )
