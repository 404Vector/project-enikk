"""One call at a time to the local LLM, within the allowed models and limits."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from enikk_kernel.errors import EnikkError
from enikk_localllm.openai_api import LocalLlmError

if TYPE_CHECKING:
    from enikk_localllm.openai_api import OpenAiApi

MODELS_SECONDS = 10.0


class RequestError(EnikkError):
    """The call asked for something this server does not allow."""


class Limits(BaseModel):
    model_config = ConfigDict(frozen=True)

    default_model: str
    models: tuple[str, ...]
    max_tokens: int
    request_seconds: float
    queue_seconds: float


class ChatResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    model: str
    text: str
    finish_reason: str | None
    prompt_tokens: int
    completion_tokens: int
    seconds: float


class ModelEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    default: bool
    context_length: int | None = None
    input_modalities: tuple[str, ...] = ()


class ModelsResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    reachable: bool
    models: tuple[ModelEntry, ...]
    detail: str = ""


class LocalLlmService:
    def __init__(self, api: OpenAiApi, limits: Limits) -> None:
        self._api = api
        self._limits = limits
        self._turn = asyncio.Lock()

    async def chat(
        self,
        *,
        prompt: str,
        system: str,
        max_tokens: int,
        temperature: float,
        think: bool,
        model: str | None,
    ) -> ChatResult:
        chosen = model or self._limits.default_model
        if chosen not in self._limits.models:
            allowed = ", ".join(self._limits.models)
            raise RequestError(f"model {chosen!r} is not allowed; use one of: {allowed}")
        if max_tokens > self._limits.max_tokens:
            raise RequestError(f"max_tokens may be at most {self._limits.max_tokens}")
        messages = [{"role": "system", "content": system}] if system else []
        messages.append({"role": "user", "content": prompt})
        try:
            async with asyncio.timeout(self._limits.queue_seconds):
                await self._turn.acquire()
        except TimeoutError as exc:
            waited = self._limits.queue_seconds
            raise RequestError(
                f"the local LLM is busy with another call; waited {waited:.0f} s"
            ) from exc
        try:
            started = time.monotonic()
            completion = await self._api.chat(
                model=chosen,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                think=think,
                timeout=self._limits.request_seconds,
            )
            seconds = time.monotonic() - started
        finally:
            self._turn.release()
        return ChatResult(
            model=completion.model,
            text=completion.text,
            finish_reason=completion.finish_reason,
            prompt_tokens=completion.prompt_tokens,
            completion_tokens=completion.completion_tokens,
            seconds=round(seconds, 2),
        )

    async def models(self) -> ModelsResult:
        try:
            found = {item.id: item for item in await self._api.models(timeout=MODELS_SECONDS)}
        except LocalLlmError as exc:
            entries = tuple(
                ModelEntry(id=name, default=name == self._limits.default_model)
                for name in self._limits.models
            )
            return ModelsResult(reachable=False, models=entries, detail=str(exc))
        entries = tuple(
            ModelEntry(
                id=name,
                default=name == self._limits.default_model,
                context_length=found[name].context_length,
                input_modalities=found[name].input_modalities,
            )
            for name in self._limits.models
            if name in found
        )
        return ModelsResult(reachable=True, models=entries)
