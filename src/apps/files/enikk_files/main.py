"""Process entry point: ``enikk-files``."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import TYPE_CHECKING, Final

import httpx
import uvicorn

from enikk_contracts.credentials import CredentialName, CredentialRequest
from enikk_contracts.routes import MCP_JWKS
from enikk_core_client import CoreClient, FileTokenSource
from enikk_core_client.credentials import wait_for_credentials
from enikk_core_client.mcp_tokens import TokenVerifier
from enikk_files.app import create_app
from enikk_files.files import Workspace
from enikk_files.service import FileService
from enikk_files.settings import FilesSettings
from enikk_files.sftpgo import SftpgoApi
from enikk_files.tools import SERVER_NAME
from enikk_kernel.errors import EnikkError
from enikk_kernel.logging import configure_logging

if TYPE_CHECKING:
    from pydantic import SecretStr

_log = logging.getLogger(__name__)

SFTPGO: Final = CredentialRequest(names=(CredentialName.SFTPGO_API_KEY,))


def main() -> None:
    settings = FilesSettings()
    configure_logging(verbose=settings.verbose)
    try:
        key = asyncio.run(_credential(settings))
        http = httpx.AsyncClient(timeout=settings.request_seconds)
        service = FileService(
            SftpgoApi(http, settings.api_url, key, account=settings.account),
            Workspace(settings.workspace),
            access=settings.access,
            deletable=settings.deletable,
            max_bytes=settings.max_file_mb * 1024 * 1024,
        )
        verifier = TokenVerifier(http, settings.core_url.rstrip("/") + MCP_JWKS)
        app = create_app(service, verifier, allowed_hosts=settings.allowed_hosts)
        _log.info(
            "starting %s port=%d api=%s access=%s max_file_mb=%d",
            SERVER_NAME,
            settings.port,
            settings.api_url,
            ";".join(f"{a}={','.join(r) or '/'}" for a, r in settings.access.items()),
            settings.max_file_mb,
        )
        uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)
    except EnikkError as error:
        _log.error("error: %s", error)
        sys.exit(error.exit_code)


async def _credential(settings: FilesSettings) -> SecretStr:
    async with CoreClient.connect(settings.core_url, FileTokenSource(settings.token_file)) as core:
        values = (await wait_for_credentials(core, SFTPGO)).values
    return values[CredentialName.SFTPGO_API_KEY]
