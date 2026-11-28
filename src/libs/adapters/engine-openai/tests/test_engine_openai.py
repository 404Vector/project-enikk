from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, cast

import httpx2 as httpx
import openai
import pydantic_core
import pytest
from pydantic import SecretStr

from enikk_contracts.agents import Limits, McpToolGrant, ToolPolicy
from enikk_contracts.common import Engine
from enikk_engine_openai.engine import OFF_REASON, OpenAiEngine, OpenAiEngineConfig
from enikk_runtime.errors import EngineError
from enikk_runtime.model import EngineJob
from enikk_runtime.testing import definition, prompt

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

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
