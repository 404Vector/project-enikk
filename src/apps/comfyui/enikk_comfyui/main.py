"""Process entry point: ``enikk-comfyui``."""

from __future__ import annotations

import logging

import httpx
import uvicorn

from enikk_comfyui.app import create_app
from enikk_comfyui.comfy_api import ComfyApi
from enikk_comfyui.defaults import DefaultModels
from enikk_comfyui.files import Workspace
from enikk_comfyui.service import ComfyService, Limits
from enikk_comfyui.settings import ComfySettings
from enikk_comfyui.tools import SERVER_NAME
from enikk_contracts.routes import MCP_JWKS
from enikk_core_client.mcp_tokens import TokenVerifier
from enikk_kernel.logging import configure_logging

_log = logging.getLogger(__name__)


def main() -> None:
    settings = ComfySettings()
    configure_logging(verbose=settings.verbose)
    http = httpx.AsyncClient(timeout=settings.request_seconds)
    service = ComfyService(
        ComfyApi(http, settings.base_url, timeout=settings.request_seconds),
        Workspace(settings.workspace),
        Limits(
            max_wait_seconds=settings.max_wait_seconds,
            poll_seconds=settings.poll_seconds,
            max_bytes=settings.max_file_mb * 1024 * 1024,
        ),
        DefaultModels(
            unet=settings.default_unet,
            clip=settings.default_clip,
            clip_type=settings.default_clip_type,
            vae=settings.default_vae,
            steps=settings.default_steps,
            cfg=settings.default_cfg,
            sampler=settings.default_sampler,
            scheduler=settings.default_scheduler,
        ),
    )
    verifier = TokenVerifier(http, settings.core_url.rstrip("/") + MCP_JWKS)
    app = create_app(service, verifier, allowed_hosts=settings.allowed_hosts)
    _log.info("starting %s port=%d url=%s", SERVER_NAME, settings.port, settings.base_url)
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)
