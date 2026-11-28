from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

import httpx2 as httpx
import openai
import pydantic_core
import pytest
from pydantic import SecretStr

from enikk_contracts.agents import Limits, McpToolGrant, ToolPolicy
from enikk_contracts.common import Engine
from enikk_contracts.delegation import AskCreated, AskRequest
from enikk_contracts.memory import MemoryMatches, MemorySearch, MemoryWritten, RememberRequest
from enikk_contracts.thread_actions import ThreadActionDone, ThreadFileRequest
from enikk_engine_openai.engine import OFF_REASON, OpenAiEngine, OpenAiEngineConfig
from enikk_runtime.errors import EngineError
from enikk_runtime.model import EngineJob
from enikk_runtime.testing import definition, prompt

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from agents import FunctionTool

pytestmark = pytest.mark.anyio

MODEL = "qwen3.5:9b"
SESSION = uuid.uuid4()


def _completion(text: str) -> dict[str, object]:
    return {
        "id": "c1",
        "object": "chat.completion",
        "created": 1,
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
    }


def _engine(
    tmp_path: Path,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    gateway: str | None = None,
) -> OpenAiEngine:
    config = OpenAiEngineConfig(
        base_url="http://llm.test/v1",
        models=(MODEL,),
        sessions_dir=tmp_path / "sessions",
        mcp_gateway=gateway,
        mcp_seconds_by_server={"files": 900.0},
    )
    client = openai.AsyncOpenAI(
        base_url=config.base_url,
        api_key="unused",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return OpenAiEngine(config, client)


def _job(text: str = "정리해 줘", **changes: object) -> EngineJob:
    base = definition("soda", engine=Engine.OPENAI)
    defn = base.model_copy(update={"limits": Limits(max_turns=4, timeout_seconds=60), **changes})
    return EngineJob(
        task_id=uuid.uuid4(),
        lease_id=uuid.uuid4(),
        attempt=1,
        session_id=SESSION,
        engine_session_id=None,
        definition=defn,
        prompt=prompt("soda", model=MODEL),
        input=text,
    )


def test_engine_and_models(tmp_path: Path) -> None:
    engine = _engine(tmp_path, lambda _: httpx.Response(500))
    assert engine.engine is Engine.OPENAI
    assert engine.accepts_model(MODEL)
    assert not engine.accepts_model("claude-test-1")


async def test_run_answers_and_keeps_the_conversation(tmp_path: Path) -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(pydantic_core.from_json(request.content))
        return httpx.Response(200, json=_completion(f"답 {len(seen)}"))

    engine = _engine(tmp_path, handler)
    first = await engine.run(_job("첫 질문"))
    assert first.text == "답 1"
    assert first.engine_session_id == str(SESSION)
    assert first.usage is not None
    assert (first.usage.input_tokens, first.usage.output_tokens) == (12, 3)
    assert seen[0]["model"] == MODEL
    assert seen[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "tools" not in seen[0] or not seen[0]["tools"]
    second = await engine.run(_job("두 번째 질문"))
    assert second.text == "답 2"
    messages = cast("list[dict[str, object]]", seen[1]["messages"])
    contents = [m["content"] for m in messages]
    assert "첫 질문" in contents
    assert "답 1" in contents
    assert (tmp_path / "sessions" / f"{SESSION}.db").exists()


@pytest.mark.parametrize("status", [502, 503])
async def test_an_unreachable_model_is_a_clear_failure(tmp_path: Path, status: int) -> None:
    engine = _engine(tmp_path, lambda _: httpx.Response(status, json={"error": "off"}))
    with pytest.raises(EngineError) as caught:
        await engine.run(_job())
    assert caught.value.reason == OFF_REASON
    assert caught.value.retryable is False


async def test_a_connection_error_is_the_same_failure(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(EngineError) as caught:
        await _engine(tmp_path, handler).run(_job())
    assert caught.value.reason == OFF_REASON


async def test_other_errors_carry_the_status(tmp_path: Path) -> None:
    engine = _engine(tmp_path, lambda _: httpx.Response(400, json={"error": "bad"}))
    with pytest.raises(EngineError, match="HTTP 400"):
        await engine.run(_job())


async def test_an_empty_answer_fails(tmp_path: Path) -> None:
    engine = _engine(tmp_path, lambda _: httpx.Response(200, json=_completion("  ")))
    with pytest.raises(EngineError, match="empty"):
        await engine.run(_job())


def test_mcp_servers_go_through_the_gateway_with_the_granted_tools(tmp_path: Path) -> None:
    engine = _engine(tmp_path, lambda _: httpx.Response(500), gateway="http://gw.test/")
    tools = ToolPolicy(
        mcp=(
            McpToolGrant(server="files", allow=("file_list", "file_move")),
            McpToolGrant(server="scheduler", allow=("list_schedules",)),
        )
    )
    job = _job(tools=tools).model_copy(update={"mcp_token": SecretStr("tok")})
    servers = engine.mcp_servers(job)
    assert [s.name for s in servers] == ["files", "scheduler"]
    params = [s.params for s in servers]
    assert params[0]["url"] == "http://gw.test/mcp/files"
    assert params[0]["headers"] == {"Authorization": "Bearer tok"}
    assert params[0]["timeout"] == 900.0
    assert params[1]["timeout"] == 330.0
    assert servers[0].tool_filter == {"allowed_tool_names": ["file_list", "file_move"]}


def test_no_mcp_without_a_gateway_or_a_token(tmp_path: Path) -> None:
    tools = ToolPolicy(mcp=(McpToolGrant(server="files", allow=("file_list",)),))
    job = _job(tools=tools)
    assert _engine(tmp_path, lambda _: httpx.Response(500)).mcp_servers(job) == []
    with_gateway = _engine(tmp_path, lambda _: httpx.Response(500), gateway="http://gw.test")
    assert with_gateway.mcp_servers(job) == []


class _Core:
    """Records what the platform tools ask core."""

    def __init__(self) -> None:
        self.files: list[ThreadFileRequest] = []
        self.remembered: list[RememberRequest] = []
        self.asked: list[AskRequest] = []

    async def remember(self, task_id: uuid.UUID, request: RememberRequest) -> MemoryWritten:
        self.remembered.append(request)
        return MemoryWritten(action="remembered", path="vault/Private/enikk/선호/x.md")

    async def search_memory(self, task_id: uuid.UUID, request: MemorySearch) -> MemoryMatches:
        return MemoryMatches(matches=())

    async def post_thread_file(
        self, task_id: uuid.UUID, request: ThreadFileRequest
    ) -> ThreadActionDone:
        self.files.append(request)
        return ThreadActionDone(action="file")

    async def ask(self, task_id: uuid.UUID, request: AskRequest) -> AskCreated:
        self.asked.append(request)
        return AskCreated(
            request_id=uuid.uuid4(),
            agent=request.agent,
            expires_at=datetime(2026, 11, 29, tzinfo=UTC),
        )


def _with_core(tmp_path: Path, core: _Core) -> OpenAiEngine:
    config = OpenAiEngineConfig(
        base_url="http://llm.test/v1",
        models=(MODEL,),
        sessions_dir=tmp_path / "sessions",
        tmp_root=tmp_path / "tmp",
    )
    return OpenAiEngine(config, memory=core, thread=core)  # type: ignore[arg-type]


def _by_name(tools: list[FunctionTool]) -> dict[str, FunctionTool]:
    return {tool.name: tool for tool in tools}


def test_platform_tools_follow_the_definition(tmp_path: Path) -> None:
    engine = _with_core(tmp_path, _Core())
    names = set(_by_name(engine.platform_tools(_job())))
    assert names == {"remember", "update_memory", "forget_memory", "recall", "send_file", "react"}
    asking = set(_by_name(engine.platform_tools(_job(asks=("enikk",)))))
    assert asking == names | {"ask_agent"}
    off = _job(tools=ToolPolicy(platform_defaults=False), asks=("enikk",))
    assert engine.platform_tools(off) == []
    plain = OpenAiEngine(
        OpenAiEngineConfig(base_url="http://x/v1", models=(MODEL,), sessions_dir=tmp_path)
    )
    assert plain.platform_tools(_job()) == []


async def test_send_file_takes_files_from_the_sessions_tmp(tmp_path: Path) -> None:
    core = _Core()
    tools = _by_name(_with_core(tmp_path, core).platform_tools(_job()))
    own = tmp_path / "tmp" / str(SESSION) / "files" / "report.txt"
    own.parent.mkdir(parents=True)
    own.write_text("정리 결과")
    other = tmp_path / "tmp" / "someone-else.txt"
    other.write_text("x")
    sent = await tools["send_file"].on_invoke_tool(None, f'{{"path": "{own}"}}')  # type: ignore[arg-type]
    refused = await tools["send_file"].on_invoke_tool(None, f'{{"path": "{other}"}}')  # type: ignore[arg-type]
    broken = await tools["send_file"].on_invoke_tool(None, "not json")  # type: ignore[arg-type]
    assert sent == "Done: sent."
    assert str(refused).startswith("Error: Only files")
    assert str(broken).startswith("Error:")
    assert [f.filename for f in core.files] == ["report.txt"]


async def test_memory_and_ask_go_to_core(tmp_path: Path) -> None:
    core = _Core()
    job = _job(asks=("enikk",))
    tools = _by_name(_with_core(tmp_path, core).platform_tools(job))
    kept = await tools["remember"].on_invoke_tool(
        None,  # type: ignore[arg-type]
        '{"kind": "fact", "title": "휴지통", "text": ".trash 를 쓴다"}',
    )
    found = await tools["recall"].on_invoke_tool(None, '{"query": "휴지통"}')  # type: ignore[arg-type]
    asked = await tools["ask_agent"].on_invoke_tool(
        None,  # type: ignore[arg-type]
        '{"agent": "enikk", "request": "휴지통을 비워 줘", "reason": "공간"}',
    )
    assert str(kept).startswith("Done (remembered)")
    assert found == "Nothing in the vault matches."
    assert "request card for enikk" in str(asked)
    assert core.remembered[0].lease_id == job.lease_id
    assert core.asked[0].request == "휴지통을 비워 줘"
