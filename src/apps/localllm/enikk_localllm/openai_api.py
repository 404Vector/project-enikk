"""A small client of the OpenAI-compatible chat completions and models API."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from enikk_kernel.errors import EnikkError

if TYPE_CHECKING:
    from collections.abc import Sequence

OFF_STATUSES: Final = frozenset({502, 503, 504})
DETAIL_CHARS: Final = 300


class LocalLlmError(EnikkError):
    """The local LLM answered with an error."""


class LocalLlmOffError(LocalLlmError):
    """The local LLM cannot be reached: the laptop is off, asleep or busy with a game."""


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Message(_Lenient):
    content: str | None = None
    reasoning_content: str | None = None


class _Choice(_Lenient):
    message: _Message
    finish_reason: str | None = None


class _Usage(_Lenient):
    prompt_tokens: int = 0
    completion_tokens: int = 0


class _Completion(_Lenient):
    model: str = ""
    choices: list[_Choice]
    usage: _Usage | None = None


class _Architecture(_Lenient):
    input_modalities: list[str] = []


class _Model(_Lenient):
    id: str
    context_length: int | None = None
    architecture: _Architecture | None = None


class _Models(_Lenient):
    data: list[_Model]


class Completion(BaseModel):
    model_config = ConfigDict(frozen=True)

    model: str
    text: str
    finish_reason: str | None
    prompt_tokens: int
    completion_tokens: int


class ModelInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    context_length: int | None
    input_modalities: tuple[str, ...]


class OpenAiApi:
    def __init__(self, http: httpx.AsyncClient, base_url: str) -> None:
        self._http = http
        self._base = base_url.rstrip("/")

    async def chat(
        self,
        *,
        model: str,
        messages: Sequence[dict[str, str]],
        max_tokens: int,
        temperature: float,
        think: bool,
        timeout: float,
    ) -> Completion:
        body: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
            "chat_template_kwargs": {"enable_thinking": think},
        }
        response = await self._send("POST", "/chat/completions", body=body, timeout=timeout)
        try:
            parsed = _Completion.model_validate_json(response.content)
        except ValidationError as exc:
            raise LocalLlmError("the local LLM gave an answer that is not a completion") from exc
        if not parsed.choices:
            raise LocalLlmError("the local LLM gave no choices")
        choice = parsed.choices[0]
        usage = parsed.usage or _Usage()
        return Completion(
            model=parsed.model or model,
            text=choice.message.content or "",
            finish_reason=choice.finish_reason,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
        )

    async def models(self, *, timeout: float) -> list[ModelInfo]:
        response = await self._send("GET", "/models", body=None, timeout=timeout)
        try:
            parsed = _Models.model_validate_json(response.content)
        except ValidationError as exc:
            raise LocalLlmError("the local LLM gave a model list it cannot read") from exc
        return [
            ModelInfo(
                id=item.id,
                context_length=item.context_length,
                input_modalities=tuple(item.architecture.input_modalities)
                if item.architecture
                else (),
            )
            for item in parsed.data
        ]

    async def _send(
        self, method: str, path: str, *, body: dict[str, Any] | None, timeout: float
    ) -> httpx.Response:
        try:
            response = await self._http.request(
                method, self._base + path, json=body, timeout=timeout
            )
        except httpx.TimeoutException as exc:
            raise LocalLlmOffError(f"the local LLM did not answer within {timeout:.0f} s") from exc
        except httpx.TransportError as exc:
            raise LocalLlmOffError(
                "the local LLM cannot be reached (the owner's laptop may be off)"
            ) from exc
        if response.status_code in OFF_STATUSES:
            raise LocalLlmOffError(
                f"the local LLM is off (HTTP {response.status_code}; the owner's laptop may be "
                "off or in use)"
            )
        if response.is_error:
            detail = response.text[:DETAIL_CHARS]
            raise LocalLlmError(
                f"the local LLM refused the request: HTTP {response.status_code}: {detail}"
            )
        return response
