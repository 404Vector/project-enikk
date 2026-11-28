from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import httpx
import pydantic_core
import pytest
from starlette.testclient import TestClient

from enikk_localllm.app import HEALTH_PATH, MCP_PATH, create_app
from enikk_localllm.openai_api import LocalLlmError, LocalLlmOffError, OpenAiApi
from enikk_localllm.service import Limits, LocalLlmService, RequestError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.anyio

BASE = "http://llm.test/v1"
HOST = "testserver"
MCP_HEADERS = {"accept": "application/json, text/event-stream", "host": HOST}
LIMITS = Limits(
    default_model="qwen3.5:9b",
    models=("qwen3.5:9b", "gemma4-it:e4b"),
    max_tokens=2048,
    request_seconds=5.0,
    queue_seconds=0.2,
)
COMPLETION = {
    "model": "qwen3.5:9b",
    "choices": [
        {
            "message": {"role": "assistant", "content": "안녕하세요", "reasoning_content": "hm"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 20, "completion_tokens": 3},
}
MODELS = {
    "data": [
        {
            "id": "qwen3.5:9b",
            "context_length": 32768,
            "architecture": {"input_modalities": ["text", "image"]},
        },
        {"id": "llama3.2:1b", "context_length": 131072},
    ]
}


def _api(handler: Callable[[httpx.Request], httpx.Response]) -> OpenAiApi:
    return OpenAiApi(httpx.AsyncClient(transport=httpx.MockTransport(handler)), BASE + "/")


def _ok(seen: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json=MODELS)
        return httpx.Response(200, json=COMPLETION)

    return handler


async def test_chat_sends_the_thinking_switch_and_gives_the_answer() -> None:
    seen: list[httpx.Request] = []
    service = LocalLlmService(_api(_ok(seen)), LIMITS)
    result = await service.chat(
        prompt="안녕", system="짧게", max_tokens=100, temperature=0.2, think=False, model=None
    )
    assert result.text == "안녕하세요"
    assert (result.prompt_tokens, result.completion_tokens) == (20, 3)
    assert str(seen[0].url) == BASE + "/chat/completions"
    body = pydantic_core.from_json(seen[0].content)
    assert body["model"] == "qwen3.5:9b"
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["messages"] == [
        {"role": "system", "content": "짧게"},
        {"role": "user", "content": "안녕"},
    ]
    assert body["stream"] is False


async def test_chat_without_system_sends_only_the_prompt() -> None:
    seen: list[httpx.Request] = []
    service = LocalLlmService(_api(_ok(seen)), LIMITS)
    await service.chat(
        prompt="hi", system="", max_tokens=10, temperature=0, think=True, model="gemma4-it:e4b"
    )
    body = pydantic_core.from_json(seen[0].content)
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["model"] == "gemma4-it:e4b"
    assert body["chat_template_kwargs"] == {"enable_thinking": True}


async def test_other_models_and_too_many_tokens_are_refused() -> None:
    seen: list[httpx.Request] = []
    service = LocalLlmService(_api(_ok(seen)), LIMITS)
    with pytest.raises(RequestError, match="not allowed"):
        await service.chat(
            prompt="x", system="", max_tokens=10, temperature=0, think=False, model="gpt-oss:20b"
        )
    with pytest.raises(RequestError, match="at most 2048"):
        await service.chat(
            prompt="x", system="", max_tokens=4096, temperature=0, think=False, model=None
        )
    assert seen == []


@pytest.mark.parametrize("status", [502, 503])
async def test_a_gateway_error_means_the_laptop_is_off(status: int) -> None:
    service = LocalLlmService(_api(lambda _: httpx.Response(status)), LIMITS)
    with pytest.raises(LocalLlmOffError, match="off"):
        await service.chat(
            prompt="x", system="", max_tokens=1, temperature=0, think=False, model=None
        )


async def test_a_connection_error_means_the_laptop_is_off() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    service = LocalLlmService(_api(handler), LIMITS)
    with pytest.raises(LocalLlmOffError, match="cannot be reached"):
        await service.chat(
            prompt="x", system="", max_tokens=1, temperature=0, think=False, model=None
        )


async def test_other_errors_carry_the_status_and_a_short_detail() -> None:
    service = LocalLlmService(_api(lambda _: httpx.Response(400, text="bad" * 500)), LIMITS)
    with pytest.raises(LocalLlmError, match="HTTP 400") as caught:
        await service.chat(
            prompt="x", system="", max_tokens=1, temperature=0, think=False, model=None
        )
    assert len(str(caught.value)) < 400


async def test_a_call_waits_for_the_one_before_and_gives_up_after_the_queue_time() -> None:
    release = asyncio.Event()

    class SlowApi(OpenAiApi):
        async def chat(self, **_: object) -> object:  # type: ignore[override]
            await release.wait()
            return await super().chat(**_)  # type: ignore[arg-type]

    seen: list[httpx.Request] = []
    api = SlowApi(httpx.AsyncClient(transport=httpx.MockTransport(_ok(seen))), BASE)
    service = LocalLlmService(api, LIMITS)
    first = asyncio.create_task(
        service.chat(prompt="1", system="", max_tokens=1, temperature=0, think=False, model=None)
    )
    await asyncio.sleep(0)
    with pytest.raises(RequestError, match="busy"):
        await service.chat(
            prompt="2", system="", max_tokens=1, temperature=0, think=False, model=None
        )
    release.set()
    assert (await first).text == "안녕하세요"


async def test_models_lists_only_the_allowed_ones_that_are_there() -> None:
    service = LocalLlmService(_api(_ok([])), LIMITS)
    result = await service.models()
    assert result.reachable is True
    assert [entry.id for entry in result.models] == ["qwen3.5:9b"]
    assert result.models[0].default is True
    assert result.models[0].input_modalities == ("text", "image")


async def test_models_says_when_the_laptop_is_off() -> None:
    service = LocalLlmService(_api(lambda _: httpx.Response(502)), LIMITS)
    result = await service.models()
    assert result.reachable is False
    assert [entry.id for entry in result.models] == ["qwen3.5:9b", "gemma4-it:e4b"]
    assert "off" in result.detail


@pytest.fixture
def mcp() -> Iterator[tuple[TestClient, list[httpx.Request]]]:
    seen: list[httpx.Request] = []
    app = create_app(LocalLlmService(_api(_ok(seen)), LIMITS), allowed_hosts=(HOST,))
    with TestClient(app) as client:
        yield client, seen


def _rpc(client: TestClient, method: str, params: dict[str, object]) -> dict[str, object]:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    response = client.post(MCP_PATH, json=body, headers=MCP_HEADERS)
    assert response.status_code == 200
    result: dict[str, object] = response.json()["result"]
    return result


def test_health(mcp: tuple[TestClient, list[httpx.Request]]) -> None:
    client, _ = mcp
    assert client.get(HEALTH_PATH).json() == {"status": "ok"}


def test_tools_are_listed(mcp: tuple[TestClient, list[httpx.Request]]) -> None:
    client, _ = mcp
    tools = _rpc(client, "tools/list", {})["tools"]
    assert {tool["name"] for tool in tools} == {"local_chat", "local_models"}  # type: ignore[attr-defined]


def test_local_chat_over_mcp(mcp: tuple[TestClient, list[httpx.Request]]) -> None:
    client, seen = mcp
    result = _rpc(client, "tools/call", {"name": "local_chat", "arguments": {"prompt": "안녕"}})
    assert result["isError"] is False
    assert result["structuredContent"]["text"] == "안녕하세요"  # type: ignore[index]
    assert pydantic_core.from_json(seen[0].content)["max_tokens"] == 1024


def test_a_refused_call_is_a_tool_error(mcp: tuple[TestClient, list[httpx.Request]]) -> None:
    client, seen = mcp
    arguments = {"prompt": "x", "model": "gpt-oss:20b"}
    result = _rpc(client, "tools/call", {"name": "local_chat", "arguments": arguments})
    assert result["isError"] is True
    assert seen == []


def test_an_unknown_host_is_refused(mcp: tuple[TestClient, list[httpx.Request]]) -> None:
    client, _ = mcp
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {**MCP_HEADERS, "host": "evil.example"}
    assert client.post(MCP_PATH, json=body, headers=headers).status_code != 200
