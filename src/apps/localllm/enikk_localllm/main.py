"""Process entry point: ``enikk-localllm``."""

from __future__ import annotations

import logging

import httpx
import uvicorn

from enikk_kernel.logging import configure_logging
from enikk_localllm.app import create_app
from enikk_localllm.openai_api import OpenAiApi
from enikk_localllm.service import Limits, LocalLlmService
from enikk_localllm.settings import LocalLlmSettings
from enikk_localllm.tools import SERVER_NAME

_log = logging.getLogger(__name__)


def main() -> None:
    settings = LocalLlmSettings()
    configure_logging(verbose=settings.verbose)
    http = httpx.AsyncClient(timeout=settings.request_seconds)
    service = LocalLlmService(
        OpenAiApi(http, settings.base_url),
        Limits(
            default_model=settings.default_model,
            models=settings.models,
            max_tokens=settings.max_tokens,
            request_seconds=settings.request_seconds,
            queue_seconds=settings.queue_seconds,
        ),
    )
    app = create_app(service, allowed_hosts=settings.allowed_hosts)
    _log.info(
        "starting %s port=%d url=%s model=%s",
        SERVER_NAME,
        settings.port,
        settings.base_url,
        settings.default_model,
    )
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)
