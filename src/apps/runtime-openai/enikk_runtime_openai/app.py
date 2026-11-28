"""Composition root: fetches the Langfuse keys from core, assembles and runs the worker."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import TYPE_CHECKING, Final

from enikk_contracts.credentials import CredentialName, CredentialRequest
from enikk_core_client import CoreClient
from enikk_core_client.credentials import wait_for_credentials
from enikk_core_client.tokens import FileTokenSource
from enikk_engine_openai.engine import OpenAiEngine
from enikk_kernel.clock import SystemClock
from enikk_kernel.errors import ConfigurationError
from enikk_langfuse.config import LangfuseConfig
from enikk_langfuse.prompts import LangfusePromptStore
from enikk_langfuse.tracing import LangfuseTracing
from enikk_runtime.worker import TaskWorker

if TYPE_CHECKING:
    from pydantic import SecretStr

    from enikk_runtime_openai.settings import RuntimeOpenAiSettings

SERVICE_NAME: Final = "enikk-runtime-openai"
CREDENTIALS: Final = CredentialRequest(
    names=(CredentialName.LANGFUSE_PUBLIC_KEY, CredentialName.LANGFUSE_SECRET_KEY)
)

_log = logging.getLogger(__name__)


class RuntimeOpenAiApp:
    def __init__(self, settings: RuntimeOpenAiSettings) -> None:
        self._settings = settings

    async def run(self) -> None:
        s = self._settings
        clock = SystemClock()
        async with CoreClient.connect(s.core_url, FileTokenSource(s.token_file)) as core:
            values = (await wait_for_credentials(core, CREDENTIALS)).values
            langfuse = LangfuseConfig(
                base_url=s.langfuse_url,
                public_key=_value(values, CredentialName.LANGFUSE_PUBLIC_KEY),
                secret_key=_value(values, CredentialName.LANGFUSE_SECRET_KEY),
            )
            prompts = LangfusePromptStore.connect(langfuse, clock)
            tracing = LangfuseTracing.connect(langfuse, service_name=SERVICE_NAME)
            engine = OpenAiEngine(s.engine_config(), memory=core, thread=core)
            worker = TaskWorker(
                core=core,
                prompts=prompts,
                engine=engine,
                clock=clock,
                policy=s.worker.to_policy(),
                observer=tracing.observer() if s.tracing else None,
            )
            loop = asyncio.get_running_loop()
            for stop_signal in (signal.SIGTERM, signal.SIGINT):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(stop_signal, worker.stop)
            _log.info(
                "%s ready: core %s, model %s, MCP %s",
                SERVICE_NAME,
                s.core_url,
                s.model.base_url,
                "on" if s.mcp.enabled else "off",
            )
            try:
                await worker.run_forever()
            finally:
                await engine.aclose()
                await prompts.aclose()
                tracing.shutdown()


def _value(values: dict[CredentialName, SecretStr], name: CredentialName) -> SecretStr:
    value = values.get(name)
    if value is None:
        raise ConfigurationError(f"core did not return credential {name}")
    return value
